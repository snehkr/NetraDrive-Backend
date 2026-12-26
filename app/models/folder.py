from datetime import datetime
from typing import Annotated, List, Optional

from bson import ObjectId
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from app.utils.time_utils import utcnow

from .user import PyObjectId

# A name as typed by a user: trimmed, never blank, never absurdly long
ItemName = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)
]


class FolderBase(BaseModel):
    name: str
    parent_id: Optional[str] = None


class FolderCreate(BaseModel):
    name: ItemName
    parent_id: Optional[str] = None


class FolderInDB(FolderBase):
    id: PyObjectId = Field(default_factory=PyObjectId, alias="_id")
    size: Optional[int] = 0
    owner_id: PyObjectId
    created_at: datetime = Field(default_factory=utcnow)
    is_deleted: bool = False
    is_starred: bool = False
    deleted_at: Optional[datetime] = None

    model_config = ConfigDict(
        arbitrary_types_allowed=True, json_encoders={ObjectId: str}
    )


class FolderTree(BaseModel):
    id: str = Field(..., alias="_id")
    name: str
    size: Optional[int] = 0
    parent_id: Optional[str] = None
    children: List["FolderTree"] = []

    model_config = ConfigDict(
        populate_by_name=True,
        arbitrary_types_allowed=True,
        json_encoders={ObjectId: str},
    )


class Breadcrumb(BaseModel):
    """A single piece of the breadcrumb path (id and name)."""

    id: str
    name: str
