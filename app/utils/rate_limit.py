import time
from collections import defaultdict, deque

from fastapi import Request, status

from app.utils.exceptions import http_exception


class RateLimiter:
    """Sliding-window limiter kept in memory (the API runs as a single process)."""

    def __init__(self, limit: int, window_seconds: int):
        self.limit = limit
        self.window = window_seconds
        self.hits: dict[str, deque[float]] = defaultdict(deque)

    def _prune(self, key: str, now: float) -> deque[float]:
        hits = self.hits[key]
        while hits and now - hits[0] > self.window:
            hits.popleft()
        return hits

    def is_limited(self, key: str) -> bool:
        limited = len(self._prune(key, time.monotonic())) >= self.limit
        if not self.hits[key]:
            del self.hits[key]
        return limited

    def hit(self, key: str):
        now = time.monotonic()
        if len(self.hits) > 10_000:
            for stale in list(self.hits):
                if not self._prune(stale, now):
                    del self.hits[stale]
        self._prune(key, now).append(now)

    def reset(self, key: str):
        self.hits.pop(key, None)


def client_ip(request: Request) -> str:
    """The address the nearest proxy saw; earlier entries can be forged."""
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[-1].strip()
    return request.client.host if request.client else "unknown"


def too_many_requests(detail: str):
    return http_exception(status.HTTP_429_TOO_MANY_REQUESTS, detail)
