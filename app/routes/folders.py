from typing import List, Optional

from bson import ObjectId
from fastapi import APIRouter, Depends, Query
from pymongo.errors import DuplicateKeyError

from app.auth.auth import get_current_user
from app.database import folder_collection
from app.models.folder import Breadcrumb, FolderCreate, FolderInDB, FolderTree
from app.models.user import UserInDB
from app.services.mutations import locked_user
from app.services.folder_service import (
    bin_folder,
    check_folder_ownership,
    find_folder_by_name,
    restore_folder,
)
from app.services.storage_service import delete_folder_permanently, list_bin
from app.utils.exceptions import conflict_exception, not_found_exception

router = APIRouter()

NAME_TAKEN = "A folder with the same name already exists in this location."


# Create a new folder
@router.post("/", response_model=FolderInDB)
async def create_folder(
    folder_data: FolderCreate, current_user: UserInDB = Depends(locked_user)
):
    # Ensure parent folder exists and is owned by the user
    parent_id = folder_data.parent_id or None
    if parent_id:
        await check_folder_ownership(parent_id, current_user.id, allow_deleted=False)

    # Case-insensitive duplicate check
    if await find_folder_by_name(folder_data.name, parent_id, current_user.id):
        raise conflict_exception(NAME_TAKEN)

    # Create new folder
    folder = FolderInDB(
        name=folder_data.name, parent_id=parent_id, owner_id=current_user.id
    )
    try:
        result = await folder_collection.insert_one(
            folder.model_dump(by_alias=True, exclude={"id"})
        )
    except DuplicateKeyError:  # Two identical requests at the same moment
        raise conflict_exception(NAME_TAKEN)
    return await folder_collection.find_one({"_id": result.inserted_id})


# List all folders
@router.get("/", response_model=List[FolderInDB])
async def list_folders(
    parent_id: Optional[str] = Query(
        None, description="ID of the parent folder to list contents of. Root if null."
    ),
    include_deleted: bool = Query(
        False, description="List the bin instead of a folder."
    ),
    is_starred: bool = Query(
        False, description="List starred folders from everywhere."
    ),
    current_user: UserInDB = Depends(get_current_user),
):
    if include_deleted:
        folders, _ = await list_bin(current_user.id)
        return [f for f in folders if f.get("is_starred") or not is_starred]

    query = {"owner_id": current_user.id, "is_deleted": False}
    if is_starred:
        query["is_starred"] = True
    else:
        query["parent_id"] = None if parent_id in (None, "", "root") else parent_id
    return await folder_collection.find(query).to_list(None)


# Get the folder tree structure
@router.get("/tree", response_model=List[FolderTree])
async def get_folder_tree(current_user: UserInDB = Depends(get_current_user)):
    """
    Retrieves all non-deleted folders for the current user and structures them
    into a nested tree hierarchy.
    """
    folders = await folder_collection.find(
        {"owner_id": current_user.id, "is_deleted": False}
    ).to_list(None)
    folders.sort(key=lambda f: f["name"].lower())

    nodes = {
        str(f["_id"]): {**f, "_id": str(f["_id"]), "children": []} for f in folders
    }
    roots = []
    for node in nodes.values():
        parent_id = node.get("parent_id")
        if not parent_id:
            roots.append(node)
        elif parent_id in nodes:
            nodes[parent_id]["children"].append(node)
        # Otherwise its parent is binned or gone, so it can't be reached
    return roots


# Get the breadcrumb path for a specific folder
@router.get("/{folder_id}/path", response_model=List[Breadcrumb])
async def get_folder_path(
    folder_id: str, current_user: UserInDB = Depends(get_current_user)
):
    """
    Given a folder ID, traverses up the hierarchy to its root
    and returns the complete breadcrumb path.
    """
    path: List[Breadcrumb] = []
    seen: set[str] = set()
    current_id: Optional[str] = folder_id

    while current_id and current_id not in seen:
        seen.add(current_id)
        folder = await folder_collection.find_one(
            {"_id": ObjectId(current_id), "owner_id": current_user.id}
        )
        if not folder:
            raise not_found_exception("Folder not found.")
        path.insert(0, Breadcrumb(id=current_id, name=folder["name"]))
        current_id = folder.get("parent_id")

    return path


# Move folder to bin
@router.put("/{folder_id}/bin")
async def move_folder_to_bin(
    folder_id: str, current_user: UserInDB = Depends(locked_user)
):
    await check_folder_ownership(folder_id, current_user.id)
    await bin_folder(folder_id, current_user.id)
    return {"message": "Folder and its contents moved to bin"}


# Restore folder from bin
@router.put("/{folder_id}/restore")
async def restore_folder_from_bin(
    folder_id: str, current_user: UserInDB = Depends(locked_user)
):
    folder = await check_folder_ownership(folder_id, current_user.id)
    if folder.get("is_deleted"):
        await restore_folder(folder, current_user.id)
    return {"message": "Folder and its contents restored"}


# Permanently delete folder
@router.delete("/{folder_id}")
async def permanently_delete_folder(
    folder_id: str, current_user: UserInDB = Depends(locked_user)
):
    folder = await check_folder_ownership(folder_id, current_user.id)
    await delete_folder_permanently(folder, current_user.id)
    return {"message": "Folder and its contents permanently deleted"}
