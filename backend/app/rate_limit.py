import time
import secrets
from collections import defaultdict, deque
from threading import Lock
from typing import Deque, DefaultDict

from fastapi import HTTPException, Request, status

from app.config import get_settings


class InMemoryRateLimiter:
    def __init__(self) -> None:
        self._hits: DefaultDict[str, Deque[float]] = defaultdict(deque)
        self._lock = Lock()
        self._last_cleanup = 0.0

    def check(self, key: str, limit: int, window_seconds: int = 60) -> None:
        with self._lock:
            now = time.monotonic()
            if now - self._last_cleanup >= window_seconds:
                self._hits = defaultdict(deque, {
                    stored_key: bucket for stored_key, bucket in self._hits.items()
                    if bucket and now - bucket[-1] < window_seconds
                })
                self._last_cleanup = now
            bucket = self._hits[key]
            while bucket and now - bucket[0] >= window_seconds:
                bucket.popleft()
            if len(bucket) >= limit:
                retry_after = max(1, int(window_seconds - (now - bucket[0])) + 1)
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail="Rate limit exceeded. Please wait before making another LLM request.",
                    headers={"Retry-After": str(retry_after)},
                )
            bucket.append(now)


rate_limiter = InMemoryRateLimiter()


def protect_expensive_call(request: Request) -> None:
    settings = get_settings()
    client = request.client.host if request.client else "unknown"
    if settings.access_token_required:
        provided = request.headers.get("x-llm-access-token")
        if not provided or not secrets.compare_digest(provided.encode("utf-8"), settings.llm_access_token.encode("utf-8")):
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing or invalid LLM access token.")
    rate_limiter.check(client, settings.rate_limit_per_minute)

