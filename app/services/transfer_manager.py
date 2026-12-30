import asyncio
import json
import logging
import time
import uuid
from contextlib import contextmanager
from typing import Coroutine, Dict, Optional

from app.database import progress_collection
from app.services.cancel_manager import cancel_manager
from app.services.ws_manager import ws_manager
from app.utils.format_utils import format_bytes, format_eta
from app.utils.time_utils import utcnow

logger = logging.getLogger(__name__)

ACTIVE_STATUSES = ("queued", "downloading", "in_progress")


class TransferCancelled(Exception):
    """The user cancelled this transfer."""


class TransferManager:
    def __init__(self, max_concurrent: int = 2):
        self.tasks: Dict[str, dict] = {}
        self.semaphore = asyncio.Semaphore(max_concurrent)
        self.bg_tasks = set()

    # -------------------------
    # Background task runner
    # -------------------------
    def fire_bg_task(self, coro):
        """Safely executes background tasks without blocking the main event loop."""
        task = asyncio.create_task(coro)
        self.bg_tasks.add(task)
        task.add_done_callback(self.bg_tasks.discard)

    # -------------------------
    # Register a task
    # -------------------------
    def start_task(
        self,
        file_name: str,
        user_id: str,
        task_id: Optional[str] = None,
        task_type: str = "main",
    ) -> str:
        """
        Register a transfer. Passing the id of a running URL job continues that
        task (download, then upload) instead of creating a second entry.
        """
        task_id = task_id or str(uuid.uuid4())
        cancel_manager.start(task_id)
        if task_id in self.tasks:
            self.tasks[task_id]["file_name"] = file_name
            return task_id
        self.tasks[task_id] = {
            "file_name": file_name,
            "status": "queued",
            "start_time": None,
            "type": task_type,
            "transferred": 0,
            "total": 0,
            "user_id": user_id,
            "error": None,
            "write_lock": asyncio.Lock(),
            "last_db_update": 0,  # Used for throttling
            "last_ws_update": 0,  # Used for throttling
        }
        self._notify(task_id, "queued")
        return task_id

    # -------------------------
    # Run a Telegram transfer
    # -------------------------
    async def run_task(self, task_id: str, coro: Coroutine, *, defer_completion=False):
        try:
            if task_id not in self.tasks:
                return {"task_id": task_id, "status": "not_found"}
            with self.interruptible(task_id):
                async with self.semaphore:
                    await self.begin_phase(task_id, "in_progress")
                    result = await coro
        except TransferCancelled:
            await self.finish_task(task_id, "cancelled")
            return {"task_id": task_id, "status": "cancelled"}
        except Exception as e:
            logger.exception("Transfer %s failed", task_id)
            await self.finish_task(task_id, "failed", str(e))
            return {"task_id": task_id, "status": "failed", "error": str(e)}
        finally:
            coro.close()  # No-op if it ran; avoids a leak if it never did

        if not defer_completion:
            await self.finish_task(task_id, "completed")
        return {"task_id": task_id, "status": "completed", "result": result}

    # -------------------------
    # Lifecycle
    # -------------------------
    @staticmethod
    def check_cancelled(task_id: str):
        if cancel_manager.is_cancelled(task_id):
            raise TransferCancelled()

    @contextmanager
    def interruptible(self, task_id: str):
        """
        Lets `cancel_task` interrupt whatever this block is waiting for: a free
        slot, a server that stopped answering. Raises TransferCancelled then.
        """
        self.check_cancelled(task_id)
        task = self.tasks[task_id]
        task["runner"] = asyncio.current_task()
        try:
            yield
        except asyncio.CancelledError:
            if not cancel_manager.is_cancelled(task_id):
                raise  # Not ours: the server is shutting down
            raise TransferCancelled() from None
        finally:
            task.pop("runner", None)

    async def begin_phase(self, task_id: str, status: str):
        """Start (or restart) counting progress under a new status."""
        task = self.tasks[task_id]
        task.update(status=status, start_time=time.time(), transferred=0, total=0)
        self._notify(task_id, "progress")
        await self._save_progress_db(task_id)

    async def finish_task(self, task_id: str, status: str, error: Optional[str] = None):
        cancel_manager.finish(task_id)
        task = self.tasks.get(task_id)
        if not task or task["status"] not in ACTIVE_STATUSES:
            return
        task["status"] = status
        task["error"] = error
        await self._save_progress_db(task_id)
        self._notify(task_id, status)
        self.fire_bg_task(self._cleanup_task(task_id))

    def reset_failed_task(self, task_id: str, user_id: str, file_name: str) -> bool:
        """Atomically re-queue a user's failed task for an explicit retry."""
        task = self.tasks.get(task_id)
        if not task or task["user_id"] != user_id or task["status"] != "failed":
            return False
        cancel_manager.start(task_id)
        task.update(
            file_name=file_name,
            status="queued",
            start_time=None,
            transferred=0,
            total=0,
            error=None,
            committing=False,
            last_db_update=0,
            last_ws_update=0,
        )
        self._notify(task_id, "queued")
        return True

    async def mark_recovered_completed(self, task_id: str):
        """Promote a failed or active task to completed after recovering a saved file."""
        cancel_manager.finish(task_id)
        task = self.tasks.get(task_id)
        if not task or task["status"] not in (*ACTIVE_STATUSES, "failed"):
            return
        task["status"] = "completed"
        task["error"] = None
        await self._save_progress_db(task_id)
        self._notify(task_id, "completed")
        self.fire_bg_task(self._cleanup_task(task_id))

    async def _cleanup_task(self, task_id: str, delay: int = 600):
        """Remove a finished task from memory after `delay` seconds (default 10 min)."""
        await asyncio.sleep(delay)
        # A retry reuses the id, so by now this may be a running transfer again
        task = self.tasks.get(task_id)
        if task and task["status"] not in ACTIVE_STATUSES:
            del self.tasks[task_id]

    # -------------------------------------------------------------
    # THROTTLE PROGRESS TO PREVENT EVENT LOOP DEADLOCK
    # -------------------------------------------------------------
    async def update_progress(self, task_id: str, transferred: int, total: int):
        task = self.tasks.get(task_id)
        if not task or task["status"] not in ACTIVE_STATUSES:
            return

        task["transferred"] = transferred
        task["total"] = total
        now = time.time()

        # 1. Throttle DB updates to once per second. The final state is written
        # by finish_task, so the 100% tick doesn't need one.
        if now - task["last_db_update"] > 1.0 and transferred != total:
            task["last_db_update"] = now
            self.fire_bg_task(self._save_progress_db(task_id))

        # 2. Throttle WebSockets to once per 0.5 seconds
        if now - task["last_ws_update"] > 0.5 or transferred == total:
            task["last_ws_update"] = now
            self._notify(task_id, "progress")

    def _notify(self, task_id: str, event: str):
        task = self.tasks[task_id]
        message = json.dumps({"event": event, "task": self._to_ui(task_id, task)})
        self.fire_bg_task(ws_manager.send_to_user(task["user_id"], message))

    # -------------------------
    # Save progress to DB
    # -------------------------
    async def _save_progress_db(self, task_id: str):
        task = self.tasks.get(task_id)
        if not task:
            return
        async with task["write_lock"]:
            await self._write_progress(task_id, task)

    async def _write_progress(self, task_id: str, task: dict):
        view = self._to_ui(task_id, task)
        fields = (
            "file_name type status error transferred total progress_percent "
            "speed_bytes_per_sec eta_seconds eta_friendly"
        ).split()
        try:
            await progress_collection.update_one(
                {"task_id": task_id, "user_id": task["user_id"]},
                {
                    "$set": {**{f: view[f] for f in fields}, "updated_at": utcnow()},
                    "$setOnInsert": {"started_at": utcnow()},
                },
                upsert=True,
            )
        except Exception:
            # History is a nice-to-have; it must never break a transfer
            logger.exception("Could not save progress of transfer %s", task_id)

    # -------------------------
    # Cancel task safely
    # -------------------------
    def cancel_task(self, task_id: str, user_id: str) -> str:
        """
        Ask a transfer to stop. Returns "cancelled", "not_found" or "finished".
        Also cancels the running task so stalled RPCs stop promptly.
        """
        task = self.tasks.get(task_id)
        if not task or task["user_id"] != user_id:
            return "not_found"
        if task["status"] not in ACTIVE_STATUSES or task.get("committing"):
            return "finished"
        already_cancelled = cancel_manager.is_cancelled(task_id)
        cancel_manager.cancel(task_id)
        if not already_cancelled and (runner := task.get("runner")):
            runner.cancel()
        return "cancelled"

    # -------------------------
    # Get tasks for UI
    # -------------------------
    def get_tasks_for_ui(self, user_id: str) -> list[dict]:
        return [
            self._to_ui(task_id, task)
            for task_id, task in self.tasks.items()
            if task["user_id"] == user_id
        ]

    @staticmethod
    def _to_ui(task_id: str, task: dict) -> dict:
        transferred, total = task["transferred"], task["total"]
        start_time = task["start_time"]
        elapsed = time.time() - start_time if start_time else 0
        speed = transferred / elapsed if elapsed > 0 else 0
        eta = max(total - transferred, 0) / speed if speed > 0 and total else None
        percent = transferred / total * 100 if total else 0
        if task["status"] == "completed":
            percent = 100
        return {
            "task_id": task_id,
            "file_name": task["file_name"],
            "status": task["status"],
            "type": task["type"],
            "error": task["error"],
            "progress_percent": round(percent, 2),
            "transferred": transferred,
            "transferred_hr": format_bytes(transferred),
            "total": total,
            "total_hr": format_bytes(total),
            "speed_bytes_per_sec": round(speed, 2),
            "eta_seconds": round(eta, 2) if eta is not None else None,
            "eta_friendly": format_eta(eta),
            "can_cancel": task["status"] in ACTIVE_STATUSES and not task.get("committing", False),
        }


transfer_manager = TransferManager()
