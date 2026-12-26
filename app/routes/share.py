# app/routes/share.py
import secrets
from datetime import timedelta
from typing import List, Optional

from bson import ObjectId
from fastapi import APIRouter, Depends, Request

from app.auth.auth import get_current_user
from app.database import file_collection, shared_link_collection
from app.models.shared_link import (
    ShareOptions,
    SharedLinkInDB,
    SharedLinkWithFile,
)
from app.models.user import UserInDB
from app.services.mutations import locked_user
from app.services.streaming import stream_response
from app.utils.exceptions import not_found_exception
from app.utils.time_utils import utcnow

router = APIRouter()  # Managing links (requires login)
public_router = APIRouter()  # Opening links


def is_live(link: Optional[dict]) -> bool:
    if not link or not link.get("is_active"):
        return False
    expires_at = link.get("expires_at")
    return expires_at is None or expires_at > utcnow()


# --- Authenticated: Create a Share Link ---
@router.post("/generate/{file_id}", response_model=SharedLinkInDB)
async def generate_share_link(
    file_id: str,
    options: Optional[ShareOptions] = None,
    current_user: UserInDB = Depends(locked_user),
):
    """
    Returns the file's link, creating it if needed. Sending options changes the
    expiry of an existing link without changing its address.
    """
    file_doc = await file_collection.find_one(
        {"_id": ObjectId(file_id), "owner_id": current_user.id, "is_deleted": False}
    )
    if not file_doc:
        raise not_found_exception("File not found")
    file_id = str(file_doc["_id"])

    expires_in_hours = (
        options.expires_in_hours if options and options.expires_in_hours else None
    )
    expires_at = (
        utcnow() + timedelta(hours=expires_in_hours) if expires_in_hours else None
    )

    existing = await shared_link_collection.find_one({"file_id": file_id})
    if is_live(existing):
        if options:
            existing["expires_at"] = expires_at
            existing["expires_in_hours"] = expires_in_hours
            await shared_link_collection.update_one(
                {"_id": existing["_id"]},
                {"$set": {"expires_at": expires_at, "expires_in_hours": expires_in_hours}},
            )
        return existing
    # A dead link stays dead: whoever still has it shouldn't regain access
    await shared_link_collection.delete_many({"file_id": file_id})

    # 96 random bits. The link is the only thing protecting the file.
    new_link = SharedLinkInDB(
        _id=secrets.token_urlsafe(12),
        file_id=file_id,
        owner_id=current_user.id,
        expires_at=expires_at,
        expires_in_hours=expires_in_hours,
    )
    await shared_link_collection.insert_one(new_link.model_dump(by_alias=True))
    return new_link


# --- Authenticated: List my links ---
@router.get("/", response_model=List[SharedLinkWithFile])
async def list_share_links(
    file_id: Optional[str] = None, current_user: UserInDB = Depends(get_current_user)
):
    query: dict = {"owner_id": current_user.id}
    if file_id:
        query["file_id"] = file_id
    links = await shared_link_collection.find(query).to_list(None)
    links = [link for link in links if is_live(link)]
    files = await file_collection.find(
        {
            "_id": {"$in": [ObjectId(link["file_id"]) for link in links]},
            "is_deleted": False,
        }
    ).to_list(None)
    by_id = {str(f["_id"]): f for f in files}

    result = [
        {
            **link,
            "file_name": by_id[link["file_id"]]["name"],
            "mime_type": by_id[link["file_id"]]["mime_type"],
            "size": by_id[link["file_id"]]["size"],
        }
        for link in links
        if link["file_id"] in by_id
    ]
    return sorted(result, key=lambda link: link["created_at"], reverse=True)


# --- Authenticated: Stop sharing ---
@router.delete("/{link_id}")
async def revoke_share_link(
    link_id: str, current_user: UserInDB = Depends(locked_user)
):
    result = await shared_link_collection.delete_one(
        {"_id": link_id, "owner_id": current_user.id}
    )
    if not result.deleted_count:
        raise not_found_exception("Link not found")
    return {"message": "The link no longer works"}


# --- Public: Access Shared File (Supports Streaming!) ---
@public_router.get("/{link_id}")
@public_router.head("/{link_id}", include_in_schema=False)
async def access_shared_file(link_id: str, request: Request, download: bool = False):
    link = await shared_link_collection.find_one({"_id": link_id})
    if not is_live(link):
        raise not_found_exception("Link not found or expired")

    file_doc = await file_collection.find_one(
        {"_id": ObjectId(link["file_id"]), "is_deleted": False}
    )
    if not file_doc:
        raise not_found_exception("This file is no longer available")

    response = await stream_response(
        file_doc,
        request,
        "attachment" if download else "inline",
        cache_control="private, no-cache",  # So that revoking works at once
    )
    # Players fetch a video in many ranges; count the visit, not every request
    range_header = request.headers.get("range", "").replace(" ", "")
    if (
        request.method == "GET"
        and response.status_code < 400
        and range_header in ("", "bytes=0-")
    ):
        await shared_link_collection.update_one({"_id": link_id}, {"$inc": {"views": 1}})
    return response
