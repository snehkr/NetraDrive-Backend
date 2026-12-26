import asyncio
import io
import logging
from typing import Optional

from bson import Binary, ObjectId

from app.database import thumbnail_collection
from app.services.telegram_service import telegram_service

try:
    from PIL import Image, ImageOps
except ImportError:  # Thumbnails are optional; the UI falls back to icons
    Image = None

logger = logging.getLogger(__name__)

THUMBNAIL_SIZE = (480, 480)
# Larger originals aren't fetched from Telegram just to draw a preview tile
MAX_SOURCE_BYTES = 20 * 1024 * 1024
MAX_PIXELS = 60_000_000

# Decoding is memory-hungry, and each fetch takes a transmission slot
_slots = asyncio.Semaphore(2)


def can_have_thumbnail(mime_type: str, size: int) -> bool:
    return (
        Image is not None
        and mime_type.startswith("image/")
        and "svg" not in mime_type
        and 0 < size <= MAX_SOURCE_BYTES
    )


def _render(source) -> Optional[bytes]:
    """Runs in a worker thread. Returns None when the image can't be read."""
    try:
        with Image.open(source) as img:
            if img.width * img.height > MAX_PIXELS:
                return None
            img.draft("RGB", THUMBNAIL_SIZE)  # Cheap downscale for JPEGs
            img = ImageOps.exif_transpose(img)
            img.thumbnail(THUMBNAIL_SIZE)
            if img.mode not in ("RGB", "RGBA"):
                img = img.convert("RGBA" if "transparency" in img.info else "RGB")
            out = io.BytesIO()
            img.save(out, "WEBP", quality=78)
            return out.getvalue()
    except Exception as e:
        logger.info("No thumbnail: %s", e)
        return None


async def _store(file_id: ObjectId, data: Optional[bytes]):
    # An empty document records "tried, not possible" so it isn't retried
    await thumbnail_collection.replace_one(
        {"_id": file_id},
        {"_id": file_id, "data": Binary(data) if data else None},
        upsert=True,
    )


async def create_from_path(file_id: ObjectId, path: str, mime_type: str, size: int):
    """Make the thumbnail while the upload is still on disk."""
    if not can_have_thumbnail(mime_type, size):
        return
    try:
        async with _slots:
            data = await asyncio.to_thread(_render, path)
        await _store(file_id, data)
    except Exception:
        logger.exception("Could not store a thumbnail")  # Never fail an upload


async def get_thumbnail(file_doc: dict) -> Optional[bytes]:
    """Stored thumbnail, or one made on first request for older files."""
    if not can_have_thumbnail(file_doc["mime_type"], file_doc["size"]):
        return None
    stored = await thumbnail_collection.find_one({"_id": file_doc["_id"]})
    if stored:
        return stored["data"]
    async with _slots:
        message = await telegram_service.get_media_message(file_doc["tg_message_id"])
        if message is None:
            return None
        original = await telegram_service.read_file(message, file_doc["size"])
        data = await asyncio.to_thread(_render, io.BytesIO(original))
    await _store(file_doc["_id"], data)
    return data
