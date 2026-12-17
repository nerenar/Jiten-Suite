"""Shared caching and rate limiting for Deck Importer, Card Info and Deck Tools."""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from typing import Any, Callable

from ..client import JitenError


class SessionCache:
    """Bounded thread-safe in-memory TTL cache."""

    def __init__(self, *, max_entries: int = 128, ttl_seconds: float = 300.0):
        self.max_entries = max_entries
        self.ttl_seconds = ttl_seconds
        self._items: OrderedDict[str, tuple[float, Any]] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: str, *, now: float | None = None) -> tuple[bool, Any]:
        with self._lock:
            entry = self._items.get(key)
            if entry is None:
                return False, None
            expires_at, value = entry
            current = time.monotonic() if now is None else now
            if current > expires_at:
                self._items.pop(key, None)
                return False, None
            self._items.move_to_end(key)
            return True, value

    def set(self, key: str, value: Any, *, ttl_seconds: float | None = None, now: float | None = None) -> None:
        ttl = self.ttl_seconds if ttl_seconds is None else ttl_seconds
        current = time.monotonic() if now is None else now
        with self._lock:
            self._items[key] = (current + ttl, value)
            self._items.move_to_end(key)
            while len(self._items) > self.max_entries:
                self._items.popitem(last=False)

    def remove_where(self, predicate: Callable[[str], bool]) -> int:
        removed = 0
        with self._lock:
            for key in [k for k in self._items if predicate(k)]:
                self._items.pop(key, None)
                removed += 1
        return removed

    def clear(self) -> None:
        with self._lock:
            self._items.clear()


class RateLimiter:
    """Tracks per-action rate-limit deadlines and short-circuits calls until they expire."""

    def __init__(self, *, now: Any = None):
        self._now = now or time.monotonic
        self._until: dict[str, float] = {}

    def check(self, bucket: str) -> JitenError | None:
        remaining = self.remaining(bucket)
        if remaining > 0:
            sec = "second" if remaining == 1 else "seconds"
            return JitenError(
                "rate_limited",
                f"Too many requests. Try again in {remaining} {sec}.",
                status=429,
                retry_after=remaining,
            )
        return None

    def record_error(self, bucket: str, error: Exception) -> None:
        if isinstance(error, JitenError) and error.kind == "rate_limited":
            wait = max(5, int(error.retry_after or 30))
            self.record(bucket, wait, default_seconds=30)

    def remaining(self, bucket: str) -> int:
        deadline = self._until.get(bucket, 0.0)
        left = deadline - self._now()
        if left > 0:
            return max(1, int(round(left)))
        self._until.pop(bucket, None)
        return 0

    def record(self, bucket: str, retry_after: int | None, *, default_seconds: int = 30) -> None:
        wait = max(1, int(retry_after or default_seconds))
        self._until[bucket] = max(self._until.get(bucket, 0.0), self._now() + wait)

    def clear(self) -> None:
        self._until.clear()
