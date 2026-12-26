import os
import re
from urllib.parse import quote

MAX_NAME_LENGTH = 255
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")


def clean_filename(name: str | None, fallback: str = "untitled") -> str:
    """Reduce a client-supplied name to a plain, printable file name."""
    name = os.path.basename((name or "").replace("\\", "/"))
    name = _CONTROL_CHARS.sub("", name).strip()
    if name in ("", ".", ".."):
        return fallback
    if len(name) > MAX_NAME_LENGTH:
        stem, ext = os.path.splitext(name)
        ext = ext[:20]
        name = stem[: MAX_NAME_LENGTH - len(ext)] + ext
    return name


def content_disposition(disposition: str, name: str) -> str:
    """
    Build a Content-Disposition header that survives non-Latin names.

    Headers are Latin-1 only, so the real name goes in the RFC 5987 `filename*`
    parameter, next to an ASCII fallback for old clients.
    """
    ascii_name = re.sub(r'[^\x20-\x7e]|["\\]', "_", name)
    return f"{disposition}; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(name, safe='')}"
