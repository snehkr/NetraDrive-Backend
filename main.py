import asyncio
import logging
import os
import re
import shutil
from contextlib import asynccontextmanager
from datetime import timedelta

from bson.errors import InvalidId
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.config import settings
from app.database import (
    fail_interrupted_transfers,
    file_collection,
    folder_collection,
    init_indexes,
)
from app.routes import (
    auth,
    bin,
    download,
    file_actions,
    files,
    folders,
    share,
    tasks,
    users,
    ws_tasks,
)
from app.services.folder_service import repair_pending_sizes
from app.services.storage_service import empty_bin
from app.services.telegram_service import telegram_service
from app.utils.body_guard import BodyGuard
from app.utils.time_utils import utcnow

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
)
logger = logging.getLogger("netradrive")


class HideTokens(logging.Filter):
    """Signed URLs open a file without a login, so keep them out of the log."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(
                re.sub(r"([?&]token=)[^&\s]+", r"\1[hidden]", a)
                if isinstance(a, str)
                else a
                for a in record.args
            )
        return True


logging.getLogger("uvicorn.access").addFilter(HideTokens())

PURGE_INTERVAL_SECONDS = 6 * 60 * 60


async def purge_bins_forever():
    """Delete binned items for good once they are older than the retention."""
    while True:
        cutoff = utcnow() - timedelta(days=settings.bin_retention_days)
        try:
            expired = {"is_deleted": True, "deleted_at": {"$lt": cutoff}}
            owners = {
                *await file_collection.distinct("owner_id", expired),
                *await folder_collection.distinct("owner_id", expired),
            }
        except Exception:
            logger.exception("Bin purge failed; it will run again later")
            owners = set()
        for owner_id in owners:
            try:
                count = await empty_bin(owner_id, before=cutoff)
                logger.info("Purged %d expired file(s) from a bin", count)
            except Exception:  # Must not stop the purge for everyone else
                logger.exception("Could not purge the bin of user %s", owner_id)
        await asyncio.sleep(PURGE_INTERVAL_SECONDS)


# Lifespan
@asynccontextmanager
async def lifespan(app: FastAPI):
    # Transfer state and per-owner metadata locks are local to this process.
    if int(os.getenv("WEB_CONCURRENCY", "1")) > 1:
        raise RuntimeError("NetraDrive requires one worker per database. Set WEB_CONCURRENCY=1.")
    # Clean Temporary Directories
    for dir_name in ("temp_uploads", "temp_downloads"):
        shutil.rmtree(dir_name, ignore_errors=True)  # Leftovers of a crash
        os.makedirs(dir_name, exist_ok=True)

    # Initialize DB Indexes
    await init_indexes()
    await repair_pending_sizes()
    await fail_interrupted_transfers()
    await telegram_service.start()
    purge = None
    if settings.bin_retention_days > 0:
        purge = asyncio.create_task(purge_bins_forever())
    yield
    if purge:
        purge.cancel()
    await telegram_service.stop()


# FastAPI app initialization
app = FastAPI(
    title="NetraDrive API",
    description="A Google Drive-like backend using Telegram for file storage.",
    version="1.1.0",
    lifespan=lifespan,
)

# Added before CORS, so that the browser can read its refusals too
app.add_middleware(BodyGuard)

# CORS Middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Content-Disposition", "Content-Range", "Accept-Ranges"],
)


# Every id in a URL is parsed with ObjectId(); a malformed one is just not found
@app.exception_handler(InvalidId)
async def invalid_id_handler(request: Request, exc: InvalidId):
    return JSONResponse(status_code=404, content={"detail": "Item not found"})


# Root endpoint
@app.get("/", tags=["Root"])
def read_root():
    return {"message": "Welcome to NetraDrive API"}


# Include Routers
app.include_router(tasks.router, prefix="/api/v1", tags=["Tasks"])
app.include_router(ws_tasks.router, prefix="/api/v1", tags=["WebSocket Tasks"])
app.include_router(auth.router, prefix="/api/v1/auth", tags=["Authentication"])
app.include_router(folders.router, prefix="/api/v1/folders", tags=["Folders"])
app.include_router(files.router, prefix="/api/v1/files", tags=["Files"])
app.include_router(bin.router, prefix="/api/v1/bin", tags=["Bin"])
app.include_router(file_actions.router, prefix="/api/v1", tags=["File Actions"])
app.include_router(download.router, prefix="/api/v1", tags=["File Download"])
app.include_router(users.router, prefix="/api/v1/users", tags=["Users"])
app.include_router(share.router, prefix="/api/v1/share", tags=["Sharing"])

# Public Route (Accessing links - Keep prefix short)
# This will make the url: yourdomain.com/s/{link_id}
app.include_router(share.public_router, prefix="/s", tags=["Public Share"])
# Links used to work under this prefix too, so keep those alive
app.include_router(share.public_router, prefix="/api/v1/share", include_in_schema=False)
