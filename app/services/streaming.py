import logging
import re
from typing import Optional

from fastapi import Request, Response, status
from fastapi.responses import StreamingResponse

from app.services.telegram_service import telegram_service
from app.utils.exceptions import http_exception, not_found_exception
from app.utils.filenames import content_disposition

logger = logging.getLogger(__name__)

# Types a browser would execute. They are user-supplied, so they open in a
# sandbox: no scripts, no access to the API's origin.
ACTIVE_TYPES = ("text/html", "application/xhtml+xml", "image/svg+xml", "text/xml",
                "application/xml")


def parse_range(header: Optional[str], size: int) -> Optional[tuple[int, int]]:
    """
    Turn a Range header into inclusive (start, end) offsets.

    Returns None when the header should be ignored (absent, malformed or
    multi-part) and raises ValueError when it can't be satisfied.
    """
    match = re.fullmatch(r"\s*bytes\s*=\s*(\d*)\s*-\s*(\d*)\s*", header or "")
    if not match or not any(match.groups()):
        return None
    first, last = match.groups()
    if not first:  # "bytes=-500": the final 500 bytes
        length = int(last)
        if length == 0 or size == 0:
            raise ValueError("Unsatisfiable range")
        return max(size - length, 0), size - 1
    start = int(first)
    end = min(int(last), size - 1) if last else size - 1
    if last and int(last) < start:
        return None
    if start >= size:
        raise ValueError("Unsatisfiable range")
    return start, end


async def stream_response(
    file_doc: dict,
    request: Request,
    disposition: str = "inline",
    cache_control: str = "private, max-age=3600",
) -> Response:
    """Serve a stored file straight from Telegram, honouring Range requests."""
    size = file_doc["size"]
    mime_type = file_doc["mime_type"]
    try:
        byte_range = parse_range(request.headers.get("range"), size)
    except ValueError:
        return Response(
            status_code=status.HTTP_416_RANGE_NOT_SATISFIABLE,
            headers={"Content-Range": f"bytes */{size}"},
        )

    # Look the message up first: once the body starts, it's too late for a 404
    try:
        message = await telegram_service.get_media_message(file_doc["tg_message_id"])
    except Exception:
        logger.exception("Could not reach Telegram")
        raise http_exception(502, "The storage backend is not responding. Try again.")
    if message is None:
        raise not_found_exception("This file no longer exists in storage")

    start, end = byte_range or (0, size - 1)
    status_code = 206 if byte_range else 200
    content_length = 0 if size == 0 else (end - start + 1)
    headers = {
        "Content-Disposition": content_disposition(disposition, file_doc["name"]),
        "Content-Length": str(content_length),
        "Accept-Ranges": "bytes",
        "Cache-Control": cache_control,
        "X-Content-Type-Options": "nosniff",
    }
    if byte_range:
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    if mime_type.split(";")[0].strip().lower() in ACTIVE_TYPES:
        headers["Content-Security-Policy"] = "sandbox"

    if request.method == "HEAD" or content_length == 0:
        return Response(
            status_code=status_code,
            media_type=mime_type,
            headers=headers,
        )

    return StreamingResponse(
        telegram_service.stream_file(message, start, end),
        status_code=status_code,
        media_type=mime_type,
        headers=headers,
    )
