# app/utils/progress.py
from pyrogram import StopTransmission

from app.services.cancel_manager import cancel_manager
from app.services.transfer_manager import transfer_manager


async def progress(current: int, total: int, task_id: str):
    """Pyrogram calls this after every chunk."""
    if cancel_manager.is_cancelled(task_id):
        # The only exception Pyrogram lets through. It logs and swallows any
        # other one, and would carry on as if the upload had succeeded.
        raise StopTransmission
    await transfer_manager.update_progress(task_id, current, total)
