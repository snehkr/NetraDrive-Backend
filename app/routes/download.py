import asyncio
import hashlib
import logging
import os
import time
import uuid
from contextlib import asynccontextmanager
from typing import Optional

import aiofiles
import httpx
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status
from pymongo.errors import PyMongoError

from app.auth.auth import get_current_user
from app.config import settings
from app.database import upload_job_collection
from app.models.file import UploadJob, URLUploadRequest, URLUploadResponse
from app.models.user import UserInDB
from app.services.folder_service import (
    check_folder_ownership,
    is_live_folder,
    parent_or_root,
)
from app.services.storage_service import (
    duplicate_message,
    guess_mime_type,
    store_file,
)
from app.services.transfer_manager import TransferCancelled, transfer_manager
from app.services.url_download import (
    UnsafeURLError,
    filename_for,
    open_url,
    resolve_public_addresses,
)
from app.utils.format_utils import format_bytes, format_eta
from app.utils.time_utils import utcnow

try:
    import magic
except ImportError:  # Needs the native libmagic, which Windows doesn't have
    magic = None

logger = logging.getLogger(__name__)
router = APIRouter()
TEMP_DOWNLOAD_DIR = "temp_downloads"
os.makedirs(TEMP_DOWNLOAD_DIR, exist_ok=True)

# Links handled at once, over all users. Each can take max_upload_bytes of disk
# until it is stored; the others wait as "queued".
MAX_LINKS = 3
_link_slots = asyncio.Semaphore(MAX_LINKS)


@asynccontextmanager
async def link_slot(job_id: str):
    with transfer_manager.interruptible(job_id):
        await _link_slots.acquire()
    try:
        yield
    finally:
        _link_slots.release()


async def update_job(job_id: str, **fields):
    await upload_job_collection.update_one(
        {"job_id": job_id}, {"$set": {**fields, "updated_at": utcnow()}}
    )


def detect_mime_type(path: str, declared: Optional[str], name: str) -> str:
    if magic:
        try:
            return magic.from_file(path, mime=True)
        except Exception as e:
            logger.info("libmagic failed: %s", e)
    return guess_mime_type(declared, name)


# ---------------------------------------------------------------------------
# The Core Background Worker Function
# ---------------------------------------------------------------------------
async def download_to_disk(url: str, path: str, job_id: str):
    """Fetch the URL, reporting progress. Returns (name, declared type, hash, size)."""
    limit = settings.max_upload_bytes
    too_large = f"The file is larger than the {format_bytes(limit)} limit."
    hash_sha256 = hashlib.sha256()
    received = 0

    async with open_url(url) as response:
        name = filename_for(url, response.headers)
        transfer_manager.tasks[job_id]["file_name"] = name
        raw_length = response.headers.get("Content-Length", "").strip()
        try:
            total = int(raw_length) if raw_length else 0
        except ValueError:
            total = 0
        if total < 0:
            total = 0
        if total > limit:
            raise ValueError(too_large)
        await update_job(
            job_id,
            status="downloading",
            file_name=name,
            total_bytes=total or None,
            total_friendly=format_bytes(total) if total else None,
        )

        start_time = last_update = time.time()
        async with aiofiles.open(path, "wb") as out_file:
            async for chunk in response.aiter_bytes():
                transfer_manager.check_cancelled(job_id)
                received += len(chunk)
                if received > limit:  # Content-Length may be absent or a lie
                    raise ValueError(too_large)
                await out_file.write(chunk)
                hash_sha256.update(chunk)
                await transfer_manager.update_progress(job_id, received, total)

                # --- Progress Calculation and DB Update (once per second) ---
                now = time.time()
                if now - last_update >= 1:
                    last_update = now
                    speed = received / (now - start_time)
                    eta = max(total - received, 0) / speed if total else None
                    await update_job(
                        job_id,
                        transferred_bytes=received,
                        progress_percent=received / total * 100 if total else 0,
                        eta_seconds=round(eta) if eta is not None else None,
                        eta_friendly=format_eta(eta) if eta is not None else None,
                    )

    if received == 0:
        raise ValueError("The link returned an empty file.")
    return name, response.headers.get("content-type"), hash_sha256.hexdigest(), received


async def process_url_download(
    url: str, job_id: str, owner: UserInDB, folder_id: Optional[str] = None
):
    """
    Downloads a file in the background and stores it. The job shows up as one
    transfer that first downloads and then uploads.
    """
    file_path = os.path.join(TEMP_DOWNLOAD_DIR, uuid.uuid4().hex)

    saved = False
    try:
        async with link_slot(job_id):
            with transfer_manager.interruptible(job_id):
                await transfer_manager.begin_phase(job_id, "downloading")
                name, declared_type, file_hash, size = await download_to_disk(
                    url, file_path, job_id
                )

            await update_job(
                job_id, status="processing", progress_percent=100, transferred_bytes=size
            )
            if reason := await duplicate_message(file_hash, owner.id):
                raise ValueError(reason)
            if not await is_live_folder(folder_id, owner.id):
                folder_id = None  # Binned while we were downloading

            document = await store_file(
                file_path,
                name,
                detect_mime_type(file_path, declared_type, name),
                file_hash,
                size,
                folder_id,
                owner,
                task_id=job_id,
            )
        saved = True
        try:
            await update_job(job_id, status="completed", file_id=document["_id"])
        except PyMongoError:
            # Never downgrade a saved upload back to failed.
            logger.exception(
                "URL upload %s saved file %s, but marking upload_job completed failed",
                job_id,
                document["_id"],
            )

    except TransferCancelled:
        await transfer_manager.finish_task(job_id, "cancelled")
        await update_job(job_id, status="cancelled")

    except Exception as e:
        if saved:
            logger.exception("URL upload %s failed after file was saved", job_id)
            return
        if isinstance(e, httpx.HTTPError):
            error = "The connection to that server failed."
        else:
            error = str(e) or type(e).__name__
        logger.warning("URL upload %s failed: %r", job_id, e)
        await transfer_manager.finish_task(job_id, "failed", error)
        await update_job(job_id, status="failed", error_message=error)

    finally:
        if os.path.exists(file_path):
            os.remove(file_path)


# ---------------------------------------------------------------------------
# API Endpoints
# ---------------------------------------------------------------------------


# URL Upload
@router.post(
    "/upload/from-url",
    response_model=URLUploadResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def upload_from_url(
    request: URLUploadRequest,
    background_tasks: BackgroundTasks,
    folder_id: Optional[str] = None,
    current_user: UserInDB = Depends(get_current_user),
):
    """
    Accepts a URL and initiates a background download process.
    Follow it (and cancel it) under /tasks, using the job id as the task id.
    """
    url = str(request.url)
    folder_id = parent_or_root(folder_id)
    if folder_id:
        await check_folder_ownership(folder_id, current_user.id, allow_deleted=False)
    try:
        await resolve_public_addresses(httpx.URL(url))
    except UnsafeURLError as e:
        raise HTTPException(status_code=400, detail=str(e))

    job = UploadJob(owner_id=current_user.id, url=url, file_name=filename_for(url))
    await upload_job_collection.insert_one(
        job.model_dump(by_alias=True, exclude={"id"})
    )
    transfer_manager.start_task(
        job.file_name, current_user.username, task_id=job.job_id, task_type="url"
    )

    background_tasks.add_task(
        process_url_download,
        url=url,
        job_id=job.job_id,
        owner=current_user,
        folder_id=folder_id or None,
    )

    return URLUploadResponse(
        message="File download accepted and is being processed in the background.",
        job_id=job.job_id,
    )


# Get Upload Status
@router.get("/upload/status/{job_id}", response_model=UploadJob)
async def get_upload_status(
    job_id: str,
    current_user: UserInDB = Depends(get_current_user),
):
    """
    Retrieves the status and download progress of a background job.
    """
    job = await upload_job_collection.find_one({"job_id": job_id})
    if not job:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Job not found."
        )
    if job["owner_id"] != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have permission to view this job.",
        )
    return job
