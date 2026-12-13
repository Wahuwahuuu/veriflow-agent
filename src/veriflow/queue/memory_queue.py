"""Single-loop, in-process delivery and lease semantics for offline workers."""

from __future__ import annotations

import asyncio
import time
import uuid
from collections import defaultdict, deque
from copy import deepcopy

from veriflow.protocols import Delivery


class InMemoryTaskQueue:
    backend_name = "memory"

    def __init__(self) -> None:
        self._jobs: dict[str, dict[str, object]] = {}
        self._pending: dict[str, tuple[Delivery, float]] = {}
        self._changed = asyncio.Event()
        self._locks: dict[str, tuple[str, float]] = {}
        self._windows: dict[str, deque[float]] = defaultdict(deque)

    async def init(self) -> None:
        return None

    async def close(self) -> None:
        return None

    async def enqueue(self, payload: dict[str, object]) -> None:
        if (key := payload.get("dispatch_key")) and any(
            item.get("dispatch_key") == key for item in self._jobs.values()
        ):
            return
        self._jobs[uuid.uuid4().hex] = deepcopy(payload)
        self._changed.set()

    async def dequeue(self, timeout_sec: float = 1.0) -> dict[str, object] | None:
        delivery = await self.reserve("legacy", timeout_sec=timeout_sec)
        return delivery.copy_payload() if delivery and await self.ack(delivery) else None

    async def reserve(
        self, consumer: str, *, timeout_sec: float = 1.0, ttl_sec: float = 120
    ) -> Delivery | None:
        if ttl_sec <= 0:
            raise ValueError("Lease TTL must be positive")
        deadline = time.monotonic() + timeout_sec
        while True:
            self._changed.clear()
            now = time.monotonic()
            wake = deadline
            for mid, job in self._jobs.items():
                pending = self._pending.get(mid)
                if pending and pending[1] > now:
                    wake = min(wake, pending[1])
                    continue
                d = Delivery(mid, job, consumer, uuid.uuid4().hex, ttl_sec)
                lock = self._locks.get(d.lock_key)
                if lock and lock[1] > now:
                    wake = min(wake, lock[1])
                    continue
                self._extend(d, now)
                return d
            if now >= deadline:
                return None
            try:
                await asyncio.wait_for(self._changed.wait(), timeout=wake - now)
            except TimeoutError:
                continue

    def _extend(self, d: Delivery, now: float) -> None:
        until = now + d.ttl_sec
        self._pending[d.message_id] = (d, until)
        self._locks[d.lock_key] = (d.lease_token, until)

    def _owns(self, d: Delivery, now: float) -> bool:
        current = self._pending.get(d.message_id)
        return bool(
            current
            and current[0] == d
            and current[1] > now
            and self._locks.get(d.lock_key) == (d.lease_token, current[1])
        )

    async def renew(self, delivery: Delivery) -> bool:
        now = time.monotonic()
        if not self._owns(delivery, now):
            return False
        self._extend(delivery, now)
        return True

    async def ack(self, delivery: Delivery) -> bool:
        if not self._owns(delivery, time.monotonic()):
            return False
        del self._jobs[delivery.message_id]
        del self._pending[delivery.message_id]
        del self._locks[delivery.lock_key]
        self._changed.set()
        return True

    async def acquire_lock(self, key: str, owner: str, ttl_sec: int = 60) -> bool:
        now = time.monotonic()
        existing = self._locks.get(key)
        if existing and existing[1] > now:
            return False
        self._locks[key] = (owner, now + ttl_sec)
        return True

    async def release_lock(self, key: str, owner: str) -> None:
        existing = self._locks.get(key)
        if existing and existing[0] == owner:
            self._locks.pop(key)
            self._changed.set()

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
