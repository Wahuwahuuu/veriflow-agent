"""Production Redis TaskQueue with atomic Lua lock release and sliding-window rate limiting."""

from __future__ import annotations

import json
import time
import uuid
from typing import Any

import redis.asyncio as aioredis

_RELEASE_LOCK_LUA = """
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("del", KEYS[1])
else
    return 0
end
"""

_SLIDING_WINDOW_LUA = """
local key = KEYS[1]
local now = tonumber(ARGV[1])
local window = tonumber(ARGV[2])
local limit = tonumber(ARGV[3])
local member = ARGV[4]
redis.call("ZREMRANGEBYSCORE", key, 0, now - window)
local count = redis.call("ZCARD", key)
if count < limit then
    redis.call("ZADD", key, now, member)
    redis.call("PEXPIRE", key, window)
    return 1
end
return 0
"""


class RedisTaskQueue:
    backend_name = "redis"

    def __init__(self, redis_url: str, *, queue_key: str = "veriflow:jobs"):
        self._redis_url = redis_url
        self._queue_key = queue_key
        self._client: Any = None

    async def init(self) -> None:
        self._client = aioredis.from_url(self._redis_url, decode_responses=True)
        await self._client.ping()

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def _require(self) -> Any:
        if self._client is None:
            raise RuntimeError("RedisTaskQueue not initialized; call await queue.init().")
        return self._client

    async def enqueue(self, payload: dict[str, object]) -> None:
        await self._require().rpush(self._queue_key, json.dumps(payload, ensure_ascii=False))

    async def dequeue(self, timeout_sec: float = 1.0) -> dict[str, object] | None:
        item = await self._require().blpop(self._queue_key, timeout=max(1, int(timeout_sec)))
        if not item:
            return None
        _, raw = item
        return dict(json.loads(raw))

    async def acquire_lock(self, key: str, owner: str, ttl_sec: int = 60) -> bool:
        ok = await self._require().set(f"veriflow:lock:{key}", owner, nx=True, px=ttl_sec * 1000)
        return bool(ok)

    async def release_lock(self, key: str, owner: str) -> None:
        await self._require().eval(_RELEASE_LOCK_LUA, 1, f"veriflow:lock:{key}", owner)

    async def allow_request(self, bucket: str, limit: int, window_sec: int) -> bool:
        now_ms = int(time.time() * 1000)
        allowed = await self._require().eval(
            _SLIDING_WINDOW_LUA,
            1,
            f"veriflow:rl:{bucket}",
            now_ms,
            window_sec * 1000,
            limit,
            f"{now_ms}-{uuid.uuid4().hex[:6]}",
        )
        return bool(allowed)
