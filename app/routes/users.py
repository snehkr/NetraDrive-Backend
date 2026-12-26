from fastapi import APIRouter, Depends
from pydantic import BaseModel

from app.auth.auth import get_current_user
from app.config import settings
from app.database import file_collection
from app.models.user import UserBase, UserInDB

router = APIRouter()


class StorageUsage(BaseModel):
    """Pydantic model for the storage usage response."""

    total_usage_bytes: int
    bin_bytes: int
    file_count: int
    # Bytes per kind of file; the values add up to total_usage_bytes
    by_category: dict[str, int]
    # Limits the web app needs to know about
    max_upload_bytes: int
    bin_retention_days: int


def category_of(mime_type: str) -> str:
    major = mime_type.split("/")[0]
    if major in ("image", "video", "audio"):
        return major
    if any(w in mime_type for w in ("zip", "rar", "7z", "tar", "compressed")):
        return "archive"
    if major == "text" or any(
        w in mime_type
        for w in ("pdf", "document", "msword", "sheet", "excel", "presentation",
                  "powerpoint", "json", "rtf", "epub")
    ):
        return "document"
    return "other"


@router.get("/me", response_model=UserBase)
async def get_me(current_user: UserInDB = Depends(get_current_user)):
    return current_user


@router.get("/me/storage", response_model=StorageUsage)
async def get_user_storage_usage(current_user: UserInDB = Depends(get_current_user)):
    """
    Calculates the storage space used by all of a user's files, the bin included.
    """
    groups = await file_collection.aggregate(
        [
            {"$match": {"owner_id": current_user.id}},
            {
                "$group": {
                    "_id": {"mime": "$mime_type", "deleted": "$is_deleted"},
                    "bytes": {"$sum": "$size"},
                    "count": {"$sum": 1},
                }
            },
        ]
    ).to_list(None)

    by_category = dict.fromkeys(
        ("image", "video", "audio", "document", "archive", "other"), 0
    )
    for group in groups:
        by_category[category_of(group["_id"].get("mime") or "")] += group["bytes"]

    return StorageUsage(
        total_usage_bytes=sum(g["bytes"] for g in groups),
        bin_bytes=sum(g["bytes"] for g in groups if g["_id"].get("deleted")),
        file_count=sum(g["count"] for g in groups),
        by_category=by_category,
        max_upload_bytes=settings.max_upload_bytes,
        bin_retention_days=settings.bin_retention_days,
    )
