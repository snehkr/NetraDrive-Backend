"""Creating and permanently deleting stored files, shared by every route."""

import logging
import mimetypes
from datetime import datetime
from typing import Optional

from bson import ObjectId
from fastapi import HTTPException, status
from pymongo.errors import DuplicateKeyError, PyMongoError

from app.database import (
    file_collection,
    folder_collection,
    shared_link_collection,
    thumbnail_collection,
)
from app.models.file import FileInDB
from app.models.user import UserInDB
from app.services import thumbnail_service
from app.services.folder_service import (
    get_all_nested_children,
    get_ancestor_folder_ids,
    is_live_folder,
    mark_sizes_dirty,
    refresh_sizes,
)
from app.services.mutations import owner_lock
from app.services.telegram_service import DELETE_BATCH, telegram_service
from app.services.transfer_manager import TransferCancelled, transfer_manager
from app.utils.exceptions import conflict_exception, http_exception

logger = logging.getLogger(__name__)

MIXED_FOLDER = (
    "This folder holds items that aren't in the bin. "
    "Restore it, move it to the bin again, then delete it."
)


class StorageError(Exception):
    """The file could not be stored in Telegram."""


def guess_mime_type(declared: Optional[str], file_name: str) -> str:
    declared = (declared or "").split(";")[0].strip().lower()
    if declared and declared != "application/octet-stream":
        return declared
    return mimetypes.guess_type(file_name)[0] or "application/octet-stream"


def _format_duplicate(existing: dict) -> str:
    if existing.get("is_deleted"):
        return (
            f'This file is already in your bin as "{existing["name"]}". '
            "Restore it instead of uploading it again."
        )
    return f'You already have this file, saved as "{existing["name"]}".'


async def duplicate_message(file_hash: str, owner_id: ObjectId) -> Optional[str]:
    """Why this content can't be stored again, or None if it is new."""
    existing = await file_collection.find_one({"hash": file_hash, "owner_id": owner_id})
    return _format_duplicate(existing) if existing else None


def _public_file_doc(doc: dict) -> dict:
    return {k: v for k, v in doc.items() if k != "upload_task_id"}


def _is_same_upload(existing: Optional[dict], task_id: Optional[str]) -> bool:
    return bool(
        existing
        and not existing.get("is_deleted")
        and task_id
        and existing.get("upload_task_id") == task_id
    )


async def _reconcile_saved_upload(
    affected: list[str], owner_id: ObjectId, file_id: ObjectId
):
    if not affected:
        return
    try:
        await refresh_sizes(affected, owner_id)
    except PyMongoError:
        # Pending size_dirty flags remain persisted for repair_pending_sizes().
        logger.exception(
            "File %s was saved, but folder size refresh failed; "
            "leaving size_dirty flags for recovery",
            file_id,
        )


async def _best_effort_refresh(affected: list[str], owner_id: ObjectId):
    if not affected:
        return
    try:
        await refresh_sizes(affected, owner_id)
    except PyMongoError:
        logger.warning(
            "Could not clear size_dirty flags immediately; recovery will reconcile them"
        )


async def _delete_duplicate_message(message_id: int, keep_message_id: int):
    if message_id == keep_message_id:
        return
    try:
        await telegram_service.delete_messages([message_id])
    except Exception:
        logger.exception("Orphaned duplicate Telegram message %s", message_id)


async def store_file(
    path: str,
    name: str,
    mime_type: str,
    file_hash: str,
    size: int,
    folder_id: Optional[str],
    owner: UserInDB,
    task_id: Optional[str] = None,
) -> dict:
    """Send a file on disk to Telegram and record it. Returns the document."""
    response = await telegram_service.upload_file(path, name, owner.username, task_id)
    if response["status"] == "cancelled":
        raise TransferCancelled()
    if response["status"] != "completed":
        raise StorageError(response.get("error") or "unknown error")

    task_id = response["task_id"]
    message_id = response["result"]["message_id"]
    inserted = False
    saved_document: Optional[dict] = None
    duplicate_of: Optional[dict] = None
    affected: list[str] = []
    try:
        # Never hold the metadata lock while waiting for a large transfer.
        async with owner_lock(owner.id):
            existing_by_hash = await file_collection.find_one(
                {"hash": file_hash, "owner_id": owner.id}
            )
            if existing_by_hash:
                if _is_same_upload(existing_by_hash, task_id):
                    saved_document = existing_by_hash
                    duplicate_of = existing_by_hash
                    inserted = True
                else:
                    raise conflict_exception(_format_duplicate(existing_by_hash))
            else:
                if not await is_live_folder(folder_id, owner.id):
                    folder_id = None
                transfer_manager.check_cancelled(task_id)
                if task := transfer_manager.tasks.get(task_id):
                    task["committing"] = True

                # Persist pending reconciliation before inserting so any outage
                # after insertion can be repaired cleanly from persisted files.
                affected = await get_ancestor_folder_ids(folder_id, owner.id)
                await mark_sizes_dirty(affected, owner.id)

                document = FileInDB(
                    name=name, mime_type=mime_type, hash=file_hash, size=size,
                    folder_id=folder_id, owner_id=owner.id,
                    tg_chat_id=response["result"]["chat_id"], tg_message_id=message_id,
                ).model_dump(by_alias=True)
                to_insert = {**document, "upload_task_id": task_id}
                try:
                    await file_collection.insert_one(to_insert)
                    saved_document = document
                except DuplicateKeyError:
                    existing = await file_collection.find_one(
                        {"hash": file_hash, "owner_id": owner.id}
                    )
                    if _is_same_upload(existing, task_id):
                        saved_document = existing
                        duplicate_of = existing
                    else:
                        await _best_effort_refresh(affected, owner.id)
                        raise conflict_exception("This file is already in your drive.")
                except PyMongoError:
                    # A dropped acknowledgement can mean the insert succeeded.
                    # Never discard the only stored copy if the outcome is unknown.
                    inserted = True
                    existing = await file_collection.find_one({"_id": document["_id"]})
                    if not existing:
                        inserted = False
                        await _best_effort_refresh(affected, owner.id)
                        raise
                    saved_document = existing
                inserted = True

            # Recompute ancestors from persisted files (idempotent, never $inc).
            saved_folder_id = saved_document.get("folder_id")
            if saved_folder_id and (duplicate_of or saved_folder_id not in affected):
                try:
                    extra = await get_ancestor_folder_ids(saved_folder_id, owner.id)
                    await mark_sizes_dirty(extra, owner.id)
                    affected = list(dict.fromkeys([*affected, *extra]))
                except PyMongoError:
                    logger.exception(
                        "Could not mark ancestors dirty for recovered file %s",
                        saved_document["_id"],
                    )

            await _reconcile_saved_upload(affected, owner.id, saved_document["_id"])
    except Exception as exc:
        if not inserted:
            try:
                await telegram_service.delete_messages([message_id])
            except Exception:
                logger.exception("Orphaned Telegram message %s", message_id)
        if isinstance(exc, TransferCancelled):
            await transfer_manager.finish_task(task_id, "cancelled")
        else:
            await transfer_manager.finish_task(
                task_id, "failed", getattr(exc, "detail", "Could not save the file")
            )
        raise

    if duplicate_of is not None:
        await _delete_duplicate_message(message_id, duplicate_of["tg_message_id"])

    await transfer_manager.finish_task(task_id, "completed")
    public_doc = _public_file_doc(saved_document)
    await thumbnail_service.create_from_path(public_doc["_id"], path, mime_type, size)
    return public_doc


async def _delete_files(files: list[dict], owner_id: ObjectId):
    """Commit each acknowledged Telegram batch before starting another.

    The caller holds the owner lock. Interrupted batches stay in the bin for
    idempotent retry and cannot be restored as working files. Ancestor folders
    are marked dirty before deleting DB file records so totals always reconcile.
    """
    if any(not f.get("is_deleted") for f in files):
        raise conflict_exception("A file is outside the bin. Refresh before deleting.")
    for offset in range(0, len(files), DELETE_BATCH):
        batch = files[offset:offset + DELETE_BATCH]
        ids = [f["_id"] for f in batch]
        query = {"_id": {"$in": ids}, "owner_id": owner_id, "is_deleted": True}
        claim = await file_collection.update_many(query, {"$set": {"delete_pending": True}})
        if claim.matched_count != len(batch):
            raise conflict_exception("Bin contents changed. Refresh before deleting.")
        try:
            await telegram_service.delete_messages(
                [f["tg_message_id"] for f in batch if f.get("tg_message_id")]
            )
        except Exception:
            logger.exception("Storage deletion interrupted after %d files", offset)
            raise http_exception(
                502, "Storage deletion was interrupted. Some files may already be gone. Retry deletion."
            )

        affected: list[str] = []
        seen: set[str] = set()
        for parent in {f.get("folder_id") for f in batch if f.get("folder_id")}:
            for ancestor_id in await get_ancestor_folder_ids(parent, owner_id):
                if ancestor_id not in seen:
                    seen.add(ancestor_id)
                    affected.append(ancestor_id)
        await mark_sizes_dirty(affected, owner_id)

        await thumbnail_collection.delete_many({"_id": {"$in": ids}})
        await shared_link_collection.delete_many({"file_id": {"$in": [str(i) for i in ids]}})
        await file_collection.delete_many(query)
        await _best_effort_refresh(affected, owner_id)


async def delete_file_permanently(file_doc: dict, owner_id: ObjectId):
    await _delete_files([file_doc], owner_id)


async def delete_folder_permanently(folder: dict, owner_id: ObjectId) -> int:
    if not folder.get("is_deleted"):
        raise conflict_exception("This folder is outside the bin. Refresh before deleting.")
    folder_id = str(folder["_id"])
    subfolder_ids, file_ids = await get_all_nested_children(folder_id, owner_id)
    tree = {
        "_id": {"$in": [ObjectId(i) for i in [folder_id, *subfolder_ids]]},
        "owner_id": owner_id,
    }
    if await folder_collection.find_one({**tree, "is_deleted": {"$ne": True}}):
        raise conflict_exception(MIXED_FOLDER)
    files = await file_collection.find(
        {"_id": {"$in": [ObjectId(i) for i in file_ids]}, "owner_id": owner_id}
    ).to_list(None)
    if any(not f.get("is_deleted") for f in files):
        raise conflict_exception(MIXED_FOLDER)
    await _delete_files(files, owner_id)
    parent_id = folder.get("parent_id")
    parent_ancestors = (
        await get_ancestor_folder_ids(parent_id, owner_id) if parent_id else []
    )
    if parent_ancestors:
        await mark_sizes_dirty(parent_ancestors, owner_id)
    await folder_collection.delete_many({**tree, "is_deleted": True})
    await _best_effort_refresh(parent_ancestors, owner_id)
    return len(files)


async def list_bin(owner_id: ObjectId, before: Optional[datetime] = None):
    """
    What sits at the top of a user's bin, as (folders, files).

    Contents of a binned folder are left out: they are restored and deleted
    together with it. `before` keeps only items binned earlier than that.
    """
    query: dict = {"owner_id": owner_id, "is_deleted": True}
    folders = await folder_collection.find(query).to_list(None)
    binned_ids = {str(f["_id"]) for f in folders}
    files = await file_collection.find(query).to_list(None)

    def include(item: dict, parent_key: str) -> bool:
        if item.get(parent_key) in binned_ids:
            return False
        deleted_at = item.get("deleted_at")
        return before is None or (deleted_at is not None and deleted_at < before)

    return (
        [f for f in folders if include(f, "parent_id")],
        [f for f in files if include(f, "folder_id")],
    )


async def empty_bin(owner_id: ObjectId, before: Optional[datetime] = None) -> int:
    """
    Permanently delete the bin's contents. Returns the number of files.

    Versions before 1.1 left live items inside binned folders. Those folders are
    kept and reported at the end, so that they don't hold up everything else.
    """
    async with owner_lock(owner_id):
        folders, files = await list_bin(owner_id, before)
        deleted, kept = 0, []
        for folder in folders:
            try:
                deleted += await delete_folder_permanently(folder, owner_id)
            except HTTPException as e:
                if e.status_code != status.HTTP_409_CONFLICT:
                    raise
                kept.append(folder["name"])
        await _delete_files(files, owner_id)
    if kept:
        names = ", ".join(f'"{name}"' for name in kept[:3])
        more = f" and {len(kept) - 3} more" if len(kept) > 3 else ""
        raise conflict_exception(
            f"Everything was deleted except {names}{more}: there are items inside "
            "that aren't in the bin. Restore, move to the bin again, then delete."
        )
    return deleted + len(files)
