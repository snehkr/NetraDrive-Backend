from typing import Optional

from fastapi import APIRouter, Depends, Query

from app.auth.auth import get_current_user
from app.database import progress_collection
from app.models.user import UserInDB
from app.services.transfer_manager import transfer_manager
from app.utils.exceptions import conflict_exception, not_found_exception

router = APIRouter(prefix="/tasks")

# All of these act on the signed-in user. A `user_id` query parameter sent by
# older clients is ignored.


# -----------------------------
# Get active tasks (from memory)
# -----------------------------
@router.get("/", summary="Get the current user's tasks")
async def get_all_tasks(current_user: UserInDB = Depends(get_current_user)):
    return transfer_manager.get_tasks_for_ui(current_user.username)


# -----------------------------
# Cancel a task
# -----------------------------
@router.post("/cancel/{task_id}", summary="Cancel a transfer task")
async def cancel_task(task_id: str, current_user: UserInDB = Depends(get_current_user)):
    outcome = transfer_manager.cancel_task(task_id, current_user.username)
    if outcome == "not_found":
        raise not_found_exception("Task not found")
    if outcome == "finished":
        raise conflict_exception("This transfer has already finished")
    return {"task_id": task_id, "status": "cancelled"}


# -----------------------------
# Get task history (from MongoDB)
# -----------------------------
@router.get("/history", summary="Get the current user's past tasks")
async def get_task_history(
    status: Optional[str] = Query(
        None, description="Filter by status (completed, in_progress, cancelled, failed)"
    ),
    limit: int = Query(50, ge=1, le=200, description="Limit number of results"),
    skip: int = Query(0, ge=0, description="Skip number of results (for pagination)"),
    current_user: UserInDB = Depends(get_current_user),
):
    query = {"user_id": current_user.username}
    if status:
        query["status"] = status

    cursor = (
        progress_collection.find(query).sort("updated_at", -1).skip(skip).limit(limit)
    )
    history = await cursor.to_list(length=limit)

    # Convert ObjectId to str
    for h in history:
        h["_id"] = str(h["_id"])

    return history
