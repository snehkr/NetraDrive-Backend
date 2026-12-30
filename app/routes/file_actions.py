import logging
import re
from enum import Enum

from bson import ObjectId
from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel
from pymongo.errors import DuplicateKeyError, PyMongoError

from app.auth.auth import get_current_user
from app.database import file_collection, folder_collection
from app.models.file import FileInDB
from app.models.folder import FolderInDB, ItemName
from app.models.user import UserInDB
from app.services.mutations import locked_user
from app.services.folder_service import (
    find_folder_by_name,
    get_ancestor_folder_ids,
    get_descendant_folder_ids,
    mark_sizes_dirty,
    parent_or_root,
    refresh_sizes,
)
from app.services.streaming import stream_response
from app.services.telegram_service import telegram_service
from app.services.transfer_manager import transfer_manager
from app.utils.exceptions import (
    conflict_exception,
    http_exception,
    not_found_exception,
)

logger = logging.getLogger(__name__)
router = APIRouter()

NAME_TAKEN = "A folder with the same name already exists in this location."


class ItemType(str, Enum):
    """The web app says "files" and "folders"; the API docs use the singular."""

    file = "file"
    files = "files"
    folder = "folder"
    folders = "folders"

    @property
    def is_folder(self) -> bool:
        return self.value.startswith("folder")

    @property
    def label(self) -> str:
        return "Folder" if self.is_folder else "File"

    @property
    def collection(self):
        return folder_collection if self.is_folder else file_collection


class RenameRequest(BaseModel):
    new_name: ItemName


class MoveRequest(BaseModel):
    new_parent_id: str | None = None


async def get_owned_item(item_type: ItemType, item_id: str, user: UserInDB) -> dict:
    item = await item_type.collection.find_one(
        {"_id": ObjectId(item_id), "owner_id": user.id}
    )
    if not item:
        raise not_found_exception(f"{item_type.label} not found.")
    return item


# Search files and folders
@router.get("/files/search/")
async def search_files_and_folders(
    q: str = Query(max_length=255),
    current_user: UserInDB = Depends(get_current_user),
    skip: int = Query(0, ge=0),
    limit: int = Query(500, ge=1, le=500),
):
    query = {
        "owner_id": current_user.id,
        "is_deleted": False,
        # Escaped: people search for "report (1)", not for a pattern
        "name": {"$regex": re.escape(q.strip()), "$options": "i"},
    }
    async def page(collection):
        return await collection.find(query).sort("_id", 1).skip(skip).limit(limit + 1).to_list(limit + 1)

    folders = await page(folder_collection)
    files = await page(file_collection)

    return {
        "folders": [FolderInDB(**f) for f in folders[:limit]],
        "files": [FileInDB(**f) for f in files[:limit]],
        "has_more": len(folders) > limit or len(files) > limit,
    }


async def update_caption(message_id: int, name: str):
    try:
        await telegram_service.edit_message_caption(message_id, name)
    except Exception as e:  # Cosmetic; the rename itself already worked
        logger.warning("Could not update a Telegram caption: %s", e)


@router.put("/{item_type}/{item_id}/rename")
async def rename_item(
    item_type: ItemType,
    item_id: str,
    request: RenameRequest,
    current_user: UserInDB = Depends(locked_user),
):
    item = await get_owned_item(item_type, item_id, current_user)
    message = {"message": f"{item_type.label} renamed successfully."}
    if item["name"] == request.new_name:
        return message

    if item_type.is_folder and await find_folder_by_name(
        request.new_name, item.get("parent_id"), current_user.id, item_id
    ):
        raise conflict_exception(NAME_TAKEN)
    try:
        await item_type.collection.update_one(
            {"_id": item["_id"]}, {"$set": {"name": request.new_name}}
        )
    except DuplicateKeyError:
        raise conflict_exception(NAME_TAKEN)

    # If it's a file, also update the caption in Telegram for consistency. Not
    # awaited: Telegram can take a minute, and we hold the user's lock.
    if not item_type.is_folder:
        transfer_manager.fire_bg_task(
            update_caption(item["tg_message_id"], request.new_name)
        )

    return message


@router.put("/{item_type}/{item_id}/move")
async def move_item(
    item_type: ItemType,
    item_id: str,
    request: MoveRequest,
    current_user: UserInDB = Depends(locked_user),
):
    """
    Moves a file or folder to a new parent folder (or to the root).
    Includes checks to prevent invalid moves and updates folder sizes.
    """
    parent_key = "parent_id" if item_type.is_folder else "folder_id"

    # 1. Check if the item to be moved exists and belongs to the user
    item = await get_owned_item(item_type, item_id, current_user)
    if item.get("is_deleted"):
        raise conflict_exception("Restore this item before moving it.")
    old_parent_id = item.get(parent_key)
    target_id = parent_or_root(request.new_parent_id)
    message = {"message": f"{item_type.label} moved successfully."}
    if target_id == old_parent_id:
        return message

    # 2. Check that the target exists, is owned by the user and is not binned
    if target_id:
        target = await folder_collection.find_one(
            {
                "_id": ObjectId(target_id),
                "owner_id": current_user.id,
                "is_deleted": False,
            }
        )
        if not target:
            raise not_found_exception("Target folder not found.")

    # 3. CRITICAL: Prevent circular moves for folders
    if item_type.is_folder:
        if item_id == target_id:
            raise http_exception(400, "Cannot move a folder into itself.")
        if target_id in await get_descendant_folder_ids(item_id, current_user.id):
            raise http_exception(
                400, "Cannot move a folder into one of its own sub-folders."
            )
        if await find_folder_by_name(
            item["name"], target_id, current_user.id, item_id
        ):
            raise conflict_exception(NAME_TAKEN)

    # Recalculate only affected ancestors from persisted files. Unlike two
    # independent increments this can safely be repeated after interruption.
    affected = await mark_sizes_dirty(
        [
            *await get_ancestor_folder_ids(old_parent_id, current_user.id),
            *await get_ancestor_folder_ids(target_id, current_user.id),
        ],
        current_user.id,
    )
    try:
        await item_type.collection.update_one(
            {"_id": item["_id"]}, {"$set": {parent_key: target_id}}
        )
    except DuplicateKeyError:
        raise conflict_exception(NAME_TAKEN)
    finally:
        if affected:
            try:
                await refresh_sizes(affected, current_user.id)
            except PyMongoError:
                # Leave size_dirty set for repair_pending_sizes() instead of
                # failing a committed move or masking a 409 Conflict.
                logger.exception(
                    "Could not refresh folder sizes after moving %s; leaving size_dirty set",
                    item["_id"],
                )

    return message


# Preview a file
@router.get("/files/{file_id}/preview")
@router.head("/files/{file_id}/preview", include_in_schema=False)
async def preview_file(
    file_id: str, request: Request, current_user: UserInDB = Depends(get_current_user)
):
    file_doc = await get_owned_item(ItemType.file, file_id, current_user)
    return await stream_response(file_doc, request, "inline")


#  Helper function to toggle the star status
async def _set_star(item_type: ItemType, item_id: str, starred: bool, user: UserInDB):
    item = await get_owned_item(item_type, item_id, user)
    await item_type.collection.update_one(
        {"_id": item["_id"]}, {"$set": {"is_starred": starred}}
    )
    action = "starred" if starred else "unstarred"
    return {"message": f"{item_type.label} {action} successfully."}


#  Endpoint to Star an Item
@router.put("/{item_type}/{item_id}/star")
async def star_item(
    item_type: ItemType,
    item_id: str,
    current_user: UserInDB = Depends(get_current_user),
):
    return await _set_star(item_type, item_id, True, current_user)


#  Endpoint to Unstar an Item
@router.put("/{item_type}/{item_id}/unstar")
async def unstar_item(
    item_type: ItemType,
    item_id: str,
    current_user: UserInDB = Depends(get_current_user),
):
    return await _set_star(item_type, item_id, False, current_user)
