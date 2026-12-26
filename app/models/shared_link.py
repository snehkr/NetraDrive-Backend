# app/models/shared_link.py
from datetime import datetime
from typing import Optional

from bson import ObjectId
from pydantic import BaseModel, ConfigDict, Field

from app.utils.time_utils import utcnow

from .user import PyObjectId


class SharedLinkBase(BaseModel):
    file_id: str
    is_active: bool = True


class ShareOptions(BaseModel):
    """Leave expires_in_hours empty for a link that never expires."""

    expires_in_hours: Optional[int] = Field(default=None, ge=1, le=24 * 365)


class SharedLinkInDB(SharedLinkBase):
    id: str = Field(alias="_id")
    owner_id: PyObjectId
    created_at: datetime = Field(default_factory=utcnow)
    expires_at: Optional[datetime] = None
    expires_in_hours: Optional[int] = None
    views: int = 0

    model_config = ConfigDict(
        populate_by_name=True,
        arbitrary_types_allowed=True,
        json_encoders={ObjectId: str},
    )


class SharedLinkWithFile(SharedLinkInDB):
    """A link plus what the owner needs to recognise the file behind it."""

    file_name: str
    mime_type: str
    size: int
