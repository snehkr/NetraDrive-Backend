import hashlib
import logging
import os
import uuid
from typing import List, Optional

import aiofiles
from bson import ObjectId
from pymongo.errors import PyMongoError
from fastapi import (
    APIRouter,
    Depends,
    File,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
)
from jose import JWTError

from app.auth.auth import create_token, decode_token, get_current_user
from app.config import settings
from app.database import file_collection
from app.models.file import FileInDB, SignedLink
from app.models.user import UserInDB
from app.services.mutations import locked_user
from app.services import thumbnail_service
from app.services.folder_service import (
    check_folder_ownership,
    get_ancestor_folder_ids,
    is_live_folder,
    mark_sizes_dirty,
    refresh_sizes,
)
from app.services.storage_service import (
    StorageError,
    _format_duplicate,
    _is_same_upload,
    _public_file_doc,
    delete_file_permanently,
    guess_mime_type,
    list_bin,
    store_file,
)
from app.services.streaming import stream_response
from app.services.transfer_manager import ACTIVE_STATUSES, TransferCancelled, transfer_manager
from app.utils.exceptions import (
    conflict_exception,
    credentials_exception,
    forbidden_exception,
    http_exception,
    not_found_exception,
)
from app.utils.filenames import clean_filename
from app.utils.time_utils import utcnow

router = APIRouter()
logger = logging.getLogger(__name__)
TEMP_DIR = "temp_uploads"
os.makedirs(TEMP_DIR, exist_ok=True)


async def get_owned_file(file_id: str, user: UserInDB) -> dict:
    file_doc = await file_collection.find_one({"_id": ObjectId(file_id)})
    if not file_doc:
        raise not_found_exception("File not found")
    if file_doc["owner_id"] != user.id:
        raise forbidden_exception("You do not own this file")
    return file_doc


def too_large() -> HTTPException:
    limit = settings.max_upload_bytes / 1024**3
    return http_exception(413, f"File size exceeds the limit of {limit:.1f} GB.")


# Upload file
@router.post("/upload", response_model=FileInDB)
async def upload_file(
    file: UploadFile = File(...),
    folder_id: Optional[str] = None,
    task_id: Optional[uuid.UUID] = Query(
        None,
        description="Id to follow and cancel this upload with under /tasks. "
        "Generated when left out.",
    ),
    current_user: UserInDB = Depends(get_current_user),
):
    if file.size is not None and file.size > settings.max_upload_bytes:
        raise too_large()

    # Verify folder ownership if folder_id is provided
    folder_id = None if folder_id in (None, "", "root") else folder_id
    if folder_id:
        await check_folder_ownership(folder_id, current_user.id, allow_deleted=False)

    task_id_str = str(task_id) if task_id else None
    existing_task = (
        transfer_manager.tasks.get(task_id_str) if task_id_str else None
    )
    if existing_task and (
        existing_task["user_id"] != current_user.username
        or existing_task["status"] in ACTIVE_STATUSES
        or existing_task["status"] == "cancelled"
    ):
        raise conflict_exception("This upload id is already in use")

    name = clean_filename(file.filename)
    # Registered before the slow parts, so that it can be cancelled in any phase
    if existing_task:
        transfer_id = task_id_str
    else:
        transfer_id = transfer_manager.start_task(
            name, current_user.username, task_id_str
        )
    # The client's name never becomes part of a path on this machine
    file_path = os.path.join(TEMP_DIR, uuid.uuid4().hex)

    try:
        # Write file to disk and compute SHA256 hash in one pass
        hash_sha256 = hashlib.sha256()
        size = 0
        async with aiofiles.open(file_path, "wb") as out_file:
            while chunk := await file.read(1024 * 1024):  # 1MB chunks
                size += len(chunk)
                if size > settings.max_upload_bytes:
                    raise too_large()
                await out_file.write(chunk)
                hash_sha256.update(chunk)
        if size == 0:
            raise http_exception(400, "Empty files can't be stored.")

        file_hash = hash_sha256.hexdigest()
        existing = await file_collection.find_one(
            {"hash": file_hash, "owner_id": current_user.id}
        )
        if existing:
            if _is_same_upload(existing, task_id_str):
                if saved_folder_id := existing.get("folder_id"):
                    try:
                        affected = await get_ancestor_folder_ids(
                            saved_folder_id, current_user.id
                        )
                        await refresh_sizes(affected, current_user.id)
                    except PyMongoError:
                        logger.exception(
                            "Could not refresh folder sizes on retry of %s",
                            existing["_id"],
                        )
                await transfer_manager.mark_recovered_completed(transfer_id)
                return FileInDB(**_public_file_doc(existing))
            raise conflict_exception(_format_duplicate(existing))

        if existing_task:
            if not transfer_manager.reset_failed_task(
                transfer_id, current_user.username, name
            ):
                raise conflict_exception("This upload id is already in use")

        transfer_manager.check_cancelled(transfer_id)

        document = await store_file(
            file_path,
            name,
            guess_mime_type(file.content_type, name),
            file_hash,
            size,
            folder_id,
            current_user,
            transfer_id,
        )
        return FileInDB(**document)

    except TransferCancelled:
        await transfer_manager.finish_task(transfer_id, "cancelled")
        raise conflict_exception("Upload cancelled")
    except StorageError as e:
        raise http_exception(502, f"Telegram upload failed: {e}")
    except HTTPException as e:
        await transfer_manager.finish_task(transfer_id, "failed", e.detail)
        raise
    except Exception:
        await transfer_manager.finish_task(transfer_id, "failed", "Server error")
        raise
    finally:
        # Ensure temporary file is always removed
        if os.path.exists(file_path):
            os.remove(file_path)


# List files
@router.get("/", response_model=List[FileInDB])
async def list_files(
    folder_id: Optional[str] = Query(
        None, description="ID of the folder to list files from. Root if null."
    ),
    include_deleted: bool = Query(
        False, description="List the bin instead of a folder."
    ),
    is_starred: bool = Query(
        False, description="List starred files from every folder."
    ),
    current_user: UserInDB = Depends(get_current_user),
):
    if include_deleted:
        _, files = await list_bin(current_user.id)
        return [f for f in files if f.get("is_starred") or not is_starred]

    query = {"owner_id": current_user.id, "is_deleted": False}
    if is_starred:
        query["is_starred"] = True
    else:
        query["folder_id"] = None if folder_id in (None, "", "root") else folder_id
    return await file_collection.find(query).to_list(None)


# Recently added files
@router.get("/recent", response_model=List[FileInDB])
async def list_recent_files(
    limit: int = Query(50, ge=1, le=200),
    current_user: UserInDB = Depends(get_current_user),
):
    cursor = file_collection.find({"owner_id": current_user.id, "is_deleted": False})
    return await cursor.sort("created_at", -1).limit(limit).to_list(limit)


# Download file
@router.get("/{file_id}/download")
@router.head("/{file_id}/download", include_in_schema=False)
async def download_file(
    file_id: str, request: Request, current_user: UserInDB = Depends(get_current_user)
):
    file_doc = await get_owned_file(file_id, current_user)
    return await stream_response(file_doc, request, "attachment")


# Create a signed URL
@router.post("/{file_id}/link", response_model=SignedLink)
async def create_signed_link(
    file_id: str,
    download: bool = False,
    current_user: UserInDB = Depends(get_current_user),
):
    """
    A private, short-lived URL for `<video>`, `<img>` and native downloads,
    which can't send an Authorization header.
    """
    file_doc = await get_owned_file(file_id, current_user)
    token = create_token(
        {
            "sub": str(file_doc["_id"]),
            "type": "stream",
            "uid": str(current_user.id),
            "dl": download,
        },
        settings.stream_token_expire_minutes,
    )
    return SignedLink(
        path=f"/api/v1/files/{file_doc['_id']}/stream?token={token}",
        expires_in=settings.stream_token_expire_minutes * 60,
    )


# Open a signed URL
@router.get("/{file_id}/stream")
@router.head("/{file_id}/stream", include_in_schema=False)
async def stream_file(file_id: str, token: str, request: Request):
    try:
        claims = decode_token(token, "stream")
    except JWTError:
        raise credentials_exception
    if claims["sub"] != file_id:
        raise credentials_exception
    file_doc = await file_collection.find_one(
        {"_id": ObjectId(file_id), "owner_id": ObjectId(claims.get("uid"))}
    )
    if not file_doc:
        raise not_found_exception("File not found")
    disposition = "attachment" if claims.get("dl") else "inline"
    return await stream_response(file_doc, request, disposition)


# Small preview image
@router.get("/{file_id}/thumbnail")
async def get_thumbnail(
    file_id: str, current_user: UserInDB = Depends(get_current_user)
):
    file_doc = await get_owned_file(file_id, current_user)
    try:
        data = await thumbnail_service.get_thumbnail(file_doc)
    except Exception:
        raise http_exception(502, "The storage backend is not responding. Try again.")
    if not data:
        raise not_found_exception("This file has no thumbnail")
    return Response(
        bytes(data),
        media_type="image/webp",
        headers={"Cache-Control": "private, max-age=604800, immutable"},
    )


# Move file to bin
@router.put("/{file_id}/bin")
async def move_file_to_bin(
    file_id: str, current_user: UserInDB = Depends(locked_user)
):
    file_doc = await get_owned_file(file_id, current_user)
    if not file_doc.get("is_deleted"):
        await file_collection.update_one(
            {"_id": file_doc["_id"]},
            {"$set": {"is_deleted": True, "deleted_at": utcnow()}},
        )
    return {"message": "File moved to bin"}


# Restore file from bin
@router.put("/{file_id}/restore")
async def restore_file_from_bin(
    file_id: str, current_user: UserInDB = Depends(locked_user)
):
    file_doc = await get_owned_file(file_id, current_user)
    if file_doc.get("delete_pending"):
        raise conflict_exception("Deletion was interrupted. Retry deletion before continuing.")
    update = {"is_deleted": False, "deleted_at": None}
    folder_id = file_doc.get("folder_id")
    moved_to_root = not await is_live_folder(folder_id, current_user.id)
    affected: list[str] = []
    if moved_to_root:  # Its folder is gone; don't restore it to nowhere
        update["folder_id"] = None
        affected = await get_ancestor_folder_ids(folder_id, current_user.id)
        await mark_sizes_dirty(affected, current_user.id)
    await file_collection.update_one({"_id": file_doc["_id"]}, {"$set": update})
    if moved_to_root:
        if affected:
            try:
                await refresh_sizes(affected, current_user.id)
            except PyMongoError:
                logger.exception(
                    "Could not refresh folder sizes after restoring %s; leaving size_dirty set",
                    file_doc["_id"],
                )
        return {"message": "File restored to My Drive"}
    return {"message": "File restored"}


@router.delete("/{file_id}")
async def permanently_delete_file(
    file_id: str, current_user: UserInDB = Depends(locked_user)
):
    file_doc = await get_owned_file(file_id, current_user)
    await delete_file_permanently(file_doc, current_user.id)
    return {"message": "File permanently deleted"}
