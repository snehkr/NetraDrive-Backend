from datetime import timedelta
from typing import Optional

from bson import ObjectId
from pymongo.collation import Collation
from pymongo.errors import PyMongoError

from app.database import file_collection, folder_collection
from app.utils.exceptions import conflict_exception, forbidden_exception, not_found_exception
from app.utils.time_utils import utcnow

# NOTE: `_id` is an ObjectId while `parent_id` / `folder_id` hold its string
# form. A $graphLookup from `_id` to `parent_id` therefore never matches, so the
# tree is walked level by level with converted ids.


def parent_or_root(folder_id: Optional[str]) -> Optional[str]:
    """Clients call the top level "root" (or leave it out); it is stored as None."""
    return None if folder_id in (None, "", "root") else folder_id


async def get_descendant_folder_ids(folder_id: str, owner_id: ObjectId) -> list[str]:
    """IDs of every folder below `folder_id` (excluding itself)."""
    seen = {folder_id}
    level = [folder_id]
    while level:
        children = await folder_collection.find(
            {"parent_id": {"$in": level}, "owner_id": owner_id}, {"_id": 1}
        ).to_list(None)
        # `seen` also protects against parent loops left in old data
        level = [cid for c in children if (cid := str(c["_id"])) not in seen]
        seen.update(level)
    seen.discard(folder_id)
    return list(seen)


async def get_ancestor_folder_ids(
    folder_id: Optional[str], owner_id: ObjectId
) -> list[str]:
    """IDs from `folder_id` (included) up to the top-level folder."""
    path: list[str] = []
    while folder_id and folder_id not in path:
        folder = await folder_collection.find_one(
            {"_id": ObjectId(folder_id), "owner_id": owner_id}, {"parent_id": 1}
        )
        if not folder:
            break
        path.append(folder_id)
        folder_id = folder.get("parent_id")
    return path


# --- Function to get all nested children (folders and files) ---
async def get_all_nested_children(
    folder_id: str, owner_id: ObjectId
) -> tuple[list[str], list[str]]:
    subfolder_ids = await get_descendant_folder_ids(folder_id, owner_id)
    files = await file_collection.find(
        {"folder_id": {"$in": [folder_id, *subfolder_ids]}, "owner_id": owner_id},
        {"_id": 1},
    ).to_list(None)
    return subfolder_ids, [str(f["_id"]) for f in files]


# --- Function to check folder ownership ---
async def check_folder_ownership(
    folder_id: str, owner_id: ObjectId, allow_deleted: bool = True
):
    folder = await folder_collection.find_one({"_id": ObjectId(folder_id)})
    if not folder or (folder.get("is_deleted") and not allow_deleted):
        raise not_found_exception("Folder not found")
    if folder["owner_id"] != owner_id:
        raise forbidden_exception("You do not own this folder")
    return folder


async def is_live_folder(folder_id: Optional[str], owner_id: ObjectId) -> bool:
    """True when items can live here: the root, or a folder outside the bin."""
    if not folder_id:
        return True
    return bool(
        await folder_collection.find_one(
            {"_id": ObjectId(folder_id), "owner_id": owner_id, "is_deleted": False},
            {"_id": 1},
        )
    )


async def find_folder_by_name(
    name: str,
    parent_id: Optional[str],
    owner_id: ObjectId,
    exclude_id: Optional[str] = None,
):
    """Case-insensitive lookup of a folder outside the bin."""
    query: dict = {
        "name": name,
        "parent_id": parent_id,
        "owner_id": owner_id,
        "is_deleted": False,
    }
    if exclude_id:
        query["_id"] = {"$ne": ObjectId(exclude_id)}
    return await folder_collection.find_one(
        query, collation=Collation(locale="en", strength=2)
    )


async def free_folder_name(
    name: str, parent_id: Optional[str], owner_id: ObjectId, exclude_id: str
) -> str:
    """`name`, or `name (1)`, `name (2)`… when it is already taken."""
    candidate, n = name, 0
    while await find_folder_by_name(candidate, parent_id, owner_id, exclude_id):
        n += 1
        candidate = f"{name} ({n})"
    return candidate


# --- Bin and restore ---
async def bin_folder(folder_id: str, owner_id: ObjectId):
    """
    Move a folder and everything inside it to the bin.

    The whole batch shares one timestamp. Items that were already in the bin
    keep their older one, which is how `restore_folder` tells them apart.
    Files and subfolders are binned before the root folder, and `pending_bin_at`
    preserves the batch timestamp across retries if interrupted mid-way.
    """
    root_oid = ObjectId(folder_id)
    root = await folder_collection.find_one(
        {"_id": root_oid, "owner_id": owner_id}, {"pending_bin_at": 1, "is_deleted": 1}
    )
    if not root or root.get("is_deleted"):
        return
    batch_at = root.get("pending_bin_at")
    # A stamp from long ago belongs to an attempt nobody retried. Reusing it
    # would make this folder look old enough to be purged right away.
    if not batch_at or utcnow() - batch_at > timedelta(days=1):
        batch_at = utcnow()
    await folder_collection.update_one(
        {"_id": root_oid, "owner_id": owner_id, "is_deleted": False},
        {"$set": {"pending_bin_at": batch_at}},
    )

    subfolder_ids, file_ids = await get_all_nested_children(folder_id, owner_id)
    update = {"$set": {"is_deleted": True, "deleted_at": batch_at}}
    for collection, ids in (
        (file_collection, file_ids),
        (folder_collection, subfolder_ids),
    ):
        if not ids:
            continue
        await collection.update_many(
            {
                "_id": {"$in": [ObjectId(i) for i in ids]},
                "owner_id": owner_id,
                "is_deleted": False,
            },
            update,
        )
    await folder_collection.update_one(
        {"_id": root_oid, "owner_id": owner_id, "is_deleted": False},
        {
            "$set": {"is_deleted": True, "deleted_at": batch_at},
            "$unset": {"pending_bin_at": ""},
        },
    )


async def restore_folder(folder: dict, owner_id: ObjectId):
    """
    Bring back a folder and what was binned together with it.

    If its old location is gone it returns to the root, and if its name was
    reused in the meantime it gets a numbered one. Children are restored before
    the root folder so an interrupted restore can be safely retried.
    """
    folder_id = str(folder["_id"])
    old_parent = folder.get("parent_id")
    parent_id = old_parent if await is_live_folder(old_parent, owner_id) else None
    name = await free_folder_name(folder["name"], parent_id, owner_id, folder_id)

    subfolder_ids, file_ids = await get_all_nested_children(folder_id, owner_id)
    if await file_collection.find_one({
        "owner_id": owner_id, "folder_id": {"$in": [folder_id, *subfolder_ids]},
        "delete_pending": True,
    }):
        raise conflict_exception("Deletion was interrupted. Retry deletion before continuing.")
    contents: dict = {"owner_id": owner_id, "is_deleted": True}
    if folder.get("deleted_at"):
        contents["deleted_at"] = {"$gte": folder["deleted_at"]}
    restored = {"$set": {"is_deleted": False, "deleted_at": None}}

    affected: list[str] = []
    if parent_id != old_parent and old_parent:
        affected = await get_ancestor_folder_ids(old_parent, owner_id)
        await mark_sizes_dirty(affected, owner_id)

    # Restore contents first so the root stays is_deleted=True until complete.
    for collection, ids in (
        (file_collection, file_ids),
        (folder_collection, subfolder_ids),
    ):
        if not ids:
            continue
        await collection.update_many(
            {**contents, "_id": {"$in": [ObjectId(i) for i in ids]}}, restored
        )

    await folder_collection.update_one(
        {"_id": folder["_id"]},
        {
            "$set": {
                "is_deleted": False,
                "deleted_at": None,
                "parent_id": parent_id,
                "name": name,
            }
        },
    )

    if affected:
        try:
            await refresh_sizes(affected, owner_id)
        except PyMongoError:
            pass  # size_dirty remains persisted for repair_pending_sizes()


# --- Sizes ---
async def calculate_folder_size(folder_id: str, owner_id: ObjectId) -> int:
    """Total size of all files within a folder and its subfolders."""
    folder_ids = [folder_id, *await get_descendant_folder_ids(folder_id, owner_id)]
    result = await file_collection.aggregate(
        [
            {"$match": {"folder_id": {"$in": folder_ids}, "owner_id": owner_id}},
            {"$group": {"_id": None, "total": {"$sum": "$size"}}},
        ]
    ).to_list(1)
    return result[0]["total"] if result else 0


async def propagate_size_change(
    folder_id: Optional[str], size_delta: int, owner_id: ObjectId
):
    """Add `size_delta` to a folder and all its parents."""
    if not folder_id or size_delta == 0:
        return
    path = await get_ancestor_folder_ids(folder_id, owner_id)
    await folder_collection.update_many(
        {"_id": {"$in": [ObjectId(fid) for fid in path]}, "owner_id": owner_id},
        {"$inc": {"size": size_delta}},
    )


def _unique_folder_ids(ids) -> list[str]:
    return list(dict.fromkeys(str(i) for i in ids if i))


async def mark_sizes_dirty(ids, owner_id: ObjectId) -> list[str]:
    """Persist pending size reconciliation for the given folders."""
    folder_ids = _unique_folder_ids(ids)
    if not folder_ids:
        return []
    await folder_collection.update_many(
        {"_id": {"$in": [ObjectId(fid) for fid in folder_ids]}, "owner_id": owner_id},
        {"$set": {"size_dirty": True}},
    )
    return folder_ids


async def refresh_sizes(ids, owner_id: ObjectId):
    for folder_id in _unique_folder_ids(ids):
        size = await calculate_folder_size(folder_id, owner_id)
        await folder_collection.update_one(
            {"_id": ObjectId(folder_id), "owner_id": owner_id},
            {"$set": {"size": size}, "$unset": {"size_dirty": ""}},
        )


async def repair_pending_sizes():
    """Recalculate every dirty folder and all of its ancestors per owner."""
    from app.services.mutations import owner_lock

    dirty_by_owner: dict[ObjectId, list[str]] = {}
    async for folder in folder_collection.find({"size_dirty": True}, {"owner_id": 1}):
        dirty_by_owner.setdefault(folder["owner_id"], []).append(str(folder["_id"]))

    for owner_id, dirty_ids in dirty_by_owner.items():
        async with owner_lock(owner_id):
            affected: list[str] = []
            seen: set[str] = set()
            for folder_id in _unique_folder_ids(dirty_ids):
                for ancestor_id in await get_ancestor_folder_ids(folder_id, owner_id):
                    if ancestor_id not in seen:
                        seen.add(ancestor_id)
                        affected.append(ancestor_id)
            if affected:
                await refresh_sizes(affected, owner_id)
