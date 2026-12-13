"""In-memory async TaskQueue implementation for local dev and CI tests."""

from __future__ import annotations

import asyncio
import time
from collections import defaultdict, deque


class InMemoryTaskQueue:
    backend_name = "memory"

    def __init__(self) -> None:
        self._queue: asyncio.Queue[dict[str, object]] = asyncio.Queue()
        self._locks: dict[str, tuple[str, float]] = {}
        self._windows: dict[str, deque[float]] = defaultdict(deque)

    async def init(self) -> None:
        return None

    async def close(self) -> None:
        return None

    async def enqueue(self, payload: dict[str, object]) -> None:
        await self._queue.put(payload)

    async def dequeue(self, timeout_sec: float = 1.0) -> dict[str, object] | None:
        try:
            return await asyncio.wait_for(self._queue.get(), timeout=timeout_sec)
        except TimeoutError:
            return None

    async def acquire_lock(self, key: str, owner: str, ttl_sec: int = 60) -> bool:
        now = time.monotonic()
        existing = self._locks.get(key)
        if existing is not None and existing[1] > now and existing[0] != owner:
            return False
        self._locks[key] = (owner, now + ttl_sec)
        return True

    async def release_lock(self, key: str, owner: str) -> None:
        existing = self._locks.get(key)
        if existing is not None and existing[0] == owner:
            self._locks.pop(key, None)

    async def allow_request(self, bucket: str, limit: int, window_sec: int) -> bool:
        now = time.monotonic()
        cutoff = now - window_sec
        q = self._windows[bucket]
        while q and q[0] < cutoff:
            q.popleft()
        if len(q) >= limit:
            return False
        q.append(now)
        return True
