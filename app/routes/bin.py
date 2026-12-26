from fastapi import APIRouter, Depends

from app.auth.auth import get_current_user
from app.models.user import UserInDB
from app.services.storage_service import empty_bin

router = APIRouter()


@router.delete("/")
async def empty_my_bin(current_user: UserInDB = Depends(get_current_user)):
    """Permanently deletes everything in the current user's bin."""
    deleted_files = await empty_bin(current_user.id)
    return {"message": "Bin emptied", "deleted_files": deleted_files}
