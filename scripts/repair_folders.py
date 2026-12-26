"""Inspect and repair nested bin flags, orphan parents, and folder sizes.

Usage:
    python -m scripts.repair_folders          # report only (no writes)
    python -m scripts.repair_folders --apply  # write the changes
"""

import argparse
import asyncio
from collections import defaultdict, deque
from dataclasses import dataclass

from bson import ObjectId

from app.database import client, file_collection, folder_collection
from app.services.folder_service import free_folder_name
from app.utils.time_utils import utcnow


@dataclass
class RepairStats:
    orphan_folders: int = 0
    orphan_files: int = 0
    nested_folders_binned: int = 0
    nested_files_binned: int = 0
    folder_sizes_fixed: int = 0
    dirty_flags_cleared: int = 0
    cycles_detected: int = 0

    def add(self, other: "RepairStats") -> None:
        self.orphan_folders += other.orphan_folders
        self.orphan_files += other.orphan_files
        self.nested_folders_binned += other.nested_folders_binned
        self.nested_files_binned += other.nested_files_binned
        self.folder_sizes_fixed += other.folder_sizes_fixed
        self.dirty_flags_cleared += other.dirty_flags_cleared
        self.cycles_detected += other.cycles_detected

    @property
    def total_changes(self) -> int:
        return (
            self.orphan_folders
            + self.orphan_files
            + self.nested_folders_binned
            + self.nested_files_binned
            + self.folder_sizes_fixed
            + self.dirty_flags_cleared
        )


def _find_cycles(by_id: dict[str, dict]) -> list[str]:
    """Return representative folder ids participating in parent cycles."""
    reported: set[str] = set()
    roots: list[str] = []
    for fid in by_id:
        path: list[str] = []
        index_by_id: dict[str, int] = {}
        current = by_id[fid].get("parent_id")
        if not current:
            continue
        current = fid
        while current and current in by_id:
            if current in index_by_id:
                cycle = frozenset(path[index_by_id[current] :])
                key = ",".join(sorted(cycle))
                if key not in reported:
                    reported.add(key)
                    roots.append(sorted(cycle)[0])
                break
            index_by_id[current] = len(path)
            path.append(current)
            current = by_id[current].get("parent_id")
    return roots


def _compute_subtree_size(
    folder_id: str,
    children: dict[str, list[str]],
    direct_sizes: dict[str, int],
) -> int:
    seen = {folder_id}
    queue = deque([folder_id])
    total = 0
    while queue:
        current = queue.popleft()
        total += direct_sizes.get(current, 0)
        for child_id in children.get(current, ()):
            if child_id not in seen:
                seen.add(child_id)
                queue.append(child_id)
    return total


async def repair_owner(owner_id: ObjectId, *, apply: bool) -> RepairStats:
    stats = RepairStats()
    folders = await folder_collection.find({"owner_id": owner_id}).to_list(None)
    files = await file_collection.find({"owner_id": owner_id}).to_list(None)

    by_id: dict[str, dict] = {str(f["_id"]): dict(f) for f in folders}
    now = utcnow()

    # 1. Re-parent folders and files whose parent folder no longer exists
    for fid, folder in by_id.items():
        parent_id = folder.get("parent_id")
        if parent_id and (parent_id == fid or parent_id not in by_id):
            stats.orphan_folders += 1
            if apply:
                update: dict = {"parent_id": None}
                if not folder.get("is_deleted"):
                    new_name = await free_folder_name(
                        folder["name"], None, owner_id, fid
                    )
                    update["name"] = new_name
                    folder["name"] = new_name
                await folder_collection.update_one(
                    {"_id": folder["_id"], "owner_id": owner_id},
                    {"$set": update},
                )
            folder["parent_id"] = None

    for file_doc in files:
        folder_id = file_doc.get("folder_id")
        if folder_id and folder_id not in by_id:
            stats.orphan_files += 1
            if apply:
                await file_collection.update_one(
                    {"_id": file_doc["_id"], "owner_id": owner_id},
                    {"$set": {"folder_id": None}},
                )
            file_doc["folder_id"] = None

    # Build parent -> children map from the repaired parent pointers
    children: dict[str, list[str]] = defaultdict(list)
    for fid, folder in by_id.items():
        parent_id = folder.get("parent_id")
        if parent_id and parent_id in by_id:
            children[parent_id].append(fid)

    # Detect any multi-node parent cycles without mutating them automatically
    cycle_ids = _find_cycles(by_id)
    if cycle_ids:
        stats.cycles_detected = len(cycle_ids)
        print(
            f"  [WARN] Owner {owner_id}: detected {len(cycle_ids)} parent cycle(s) "
            f"starting at {', '.join(cycle_ids)}"
        )

    # 2. Propagate bin status to nested folders and files inside binned folders
    binned_at: dict[str, object] = {}
    queue: deque[str] = deque()
    for fid, folder in by_id.items():
        if folder.get("is_deleted"):
            binned_at[fid] = folder.get("deleted_at") or now
            queue.append(fid)

    folders_to_bin: dict[str, object] = {}
    while queue:
        current = queue.popleft()
        deleted_at = binned_at[current]
        for child_id in children.get(current, ()):
            if child_id in binned_at:
                continue
            binned_at[child_id] = deleted_at
            folders_to_bin[child_id] = deleted_at
            queue.append(child_id)

    for fid, deleted_at in folders_to_bin.items():
        stats.nested_folders_binned += 1
        by_id[fid]["is_deleted"] = True
        by_id[fid]["deleted_at"] = deleted_at
        if apply:
            await folder_collection.update_one(
                {"_id": by_id[fid]["_id"], "owner_id": owner_id},
                {"$set": {"is_deleted": True, "deleted_at": deleted_at}},
            )

    for file_doc in files:
        folder_id = file_doc.get("folder_id")
        if not file_doc.get("is_deleted") and folder_id in binned_at:
            stats.nested_files_binned += 1
            deleted_at = binned_at[folder_id]
            file_doc["is_deleted"] = True
            file_doc["deleted_at"] = deleted_at
            if apply:
                await file_collection.update_one(
                    {"_id": file_doc["_id"], "owner_id": owner_id},
                    {"$set": {"is_deleted": True, "deleted_at": deleted_at}},
                )

    # 3. Recompute folder sizes from all files (matching calculate_folder_size)
    direct_sizes: dict[str, int] = defaultdict(int)
    for file_doc in files:
        folder_id = file_doc.get("folder_id")
        if folder_id and folder_id in by_id:
            direct_sizes[folder_id] += file_doc.get("size") or 0

    for fid, folder in by_id.items():
        expected = _compute_subtree_size(fid, children, direct_sizes)
        wrong_size = folder.get("size") != expected
        is_dirty = bool(folder.get("size_dirty"))
        if not wrong_size and not is_dirty:
            continue
        if wrong_size:
            stats.folder_sizes_fixed += 1
        if is_dirty:
            stats.dirty_flags_cleared += 1
        if apply:
            await folder_collection.update_one(
                {"_id": folder["_id"], "owner_id": owner_id},
                {"$set": {"size": expected}, "$unset": {"size_dirty": ""}},
            )

    return stats


async def run(*, apply: bool) -> int:
    mode = "APPLY" if apply else "REPORT ONLY"
    print(f"Running folder repair ({mode})...")
    if apply:
        print("Ensure the API server is stopped before applying repairs.")

    try:
        owners = sorted(
            {
                *await folder_collection.distinct("owner_id"),
                *await file_collection.distinct("owner_id"),
            },
            key=str,
        )
        totals = RepairStats()
        for owner_id in owners:
            stats = await repair_owner(owner_id, apply=apply)
            totals.add(stats)
            if stats.total_changes or stats.cycles_detected:
                print(
                    f"Owner {owner_id}: "
                    f"orphan_folders={stats.orphan_folders}, "
                    f"orphan_files={stats.orphan_files}, "
                    f"nested_folders_binned={stats.nested_folders_binned}, "
                    f"nested_files_binned={stats.nested_files_binned}, "
                    f"folder_sizes_fixed={stats.folder_sizes_fixed}, "
                    f"dirty_flags_cleared={stats.dirty_flags_cleared}"
                )

        verb = "Repaired" if apply else "Would repair"
        print(
            f"\nSummary ({len(owners)} owner(s)): {verb} {totals.total_changes} issue(s) "
            f"(orphan_folders={totals.orphan_folders}, "
            f"orphan_files={totals.orphan_files}, "
            f"nested_folders_binned={totals.nested_folders_binned}, "
            f"nested_files_binned={totals.nested_files_binned}, "
            f"folder_sizes_fixed={totals.folder_sizes_fixed}, "
            f"dirty_flags_cleared={totals.dirty_flags_cleared}, "
            f"cycles_detected={totals.cycles_detected})."
        )
        if not apply and totals.total_changes:
            print("Re-run with --apply to write these changes.")
        return 0
    finally:
        client.close()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Inspect and repair nested bin status, orphan parents, and folder sizes."
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Write the changes to MongoDB (default is report only).",
    )
    args = parser.parse_args()
    raise SystemExit(asyncio.run(run(apply=args.apply)))


if __name__ == "__main__":
    main()
