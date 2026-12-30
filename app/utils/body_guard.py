from fastapi import HTTPException, status
from starlette.datastructures import Headers
from starlette.responses import JSONResponse

from app.auth.auth import user_from_access_token
from app.config import settings
from app.utils.exceptions import http_exception

MB = 1024 * 1024
UPLOAD_PATH = "/api/v1/files/upload"
MAX_BODY_BYTES = MB  # Everything except an upload is a few lines of JSON
MULTIPART_OVERHEAD = MB


def upload_too_large() -> HTTPException:
    limit = settings.max_upload_bytes / 1024**3
    return http_exception(413, f"File size exceeds the limit of {limit:.1f} GB.")


class BodyGuard:
    """
    Turns away anonymous uploads and oversized bodies before they are read.

    FastAPI stores a request's whole body before it runs any dependency, the
    login check included. Without this, anyone could fill the disk with uploads
    that are only rejected once they have arrived.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        headers = Headers(scope=scope)
        is_upload = scope["method"] == "POST" and scope["path"] == UPLOAD_PATH
        if is_upload:
            limit = settings.max_upload_bytes + MULTIPART_OVERHEAD
            too_large = upload_too_large()
        else:
            limit = MAX_BODY_BYTES
            too_large = http_exception(413, "The request is too large.")

        try:
            if is_upload:
                scheme, _, token = headers.get("authorization", "").partition(" ")
                if scheme.lower() != "bearer":
                    raise http_exception(
                        status.HTTP_401_UNAUTHORIZED, "Not authenticated"
                    )
                await user_from_access_token(token)
            declared = headers.get("content-length", "")
            if declared.isdigit() and int(declared) > limit:
                raise too_large
        except HTTPException as e:
            response = JSONResponse({"detail": e.detail}, e.status_code)
            return await response(scope, receive, send)

        received = 0

        async def counted_receive():  # A chunked body doesn't declare its size
            nonlocal received
            message = await receive()
            received += len(message.get("body", b""))
            if received > limit:
                raise too_large
            return message

        await self.app(scope, counted_receive, send)
