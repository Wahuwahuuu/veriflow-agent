"""Redis 7 Streams. Each stream belongs to one worker group."""

from __future__ import annotations

import json
import math
import time
import uuid
from typing import Any

import redis.asyncio as aioredis
from redis.exceptions import ResponseError

from veriflow.protocols import Delivery

_PUBLISH_LUA = """
local id = redis.call('HGET',KEYS[2],ARGV[1])
if id and #redis.call('XRANGE',KEYS[1],id,id) > 0 then return id end
local msg = redis.call('XADD',KEYS[1],'*','payload',ARGV[2])
redis.call('HSET',KEYS[2],ARGV[1],msg)
return msg
"""

_RELEASE_LOCK_LUA = """
if redis.call("GET", KEYS[1]) == ARGV[1] then return redis.call("DEL", KEYS[1]) end
return 0
"""

# PEL ownership and the lease must agree at the instant of each mutation.
# XACK alone is not consumer-specific. JUSTID avoids incrementing the retry count.
_RECEIPT_LUA = """
local stream, lock = KEYS[1], KEYS[2]
local op, group, id, consumer, token, ttl = unpack(ARGV)
local pending = redis.call('XPENDING', stream, group, id, id, 1)
if #pending ~= 1 or pending[1][2] ~= consumer then return 0 end
if op == 'reserve' then
    return redis.call('SET', lock, token, 'NX', 'PX', ttl) and 1 or 0
end
if redis.call('GET', lock) ~= token then return 0 end
if op == 'renew' then
    local ids = redis.call('XCLAIM', stream, group, consumer, 0, id, 'IDLE', 0, 'JUSTID')
    if #ids ~= 1 then return 0 end
    return redis.call('PEXPIRE', lock, ttl)
end
if op == 'ack' and redis.call('XACK', stream, group, id) == 1 then
    if ARGV[7] ~= '' and redis.call('HGET',KEYS[3],ARGV[7]) == id then
        redis.call('HDEL', KEYS[3], ARGV[7])
    end
    redis.call('XDEL', stream, id)
    redis.call('DEL', lock)
    return 1
end
return 0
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
    group = "workers"

    def __init__(self, redis_url: str, *, queue_key: str = "veriflow:jobs"):
        self._redis_url = redis_url
        self._prefix = queue_key
        self.stream = f"{queue_key}:stream:v1"  # never reinterpret the old list
        self._cursor = "0-0"
        self._client: Any = None

    async def init(self) -> None:
        self._client = aioredis.from_url(self._redis_url, decode_responses=True)
        try:
            try:
                await self._client.xgroup_create(self.stream, self.group, id="0-0", mkstream=True)
            except ResponseError as exc:
                if not str(exc).startswith("BUSYGROUP"):
                    raise
        except BaseException:
            await self.close()
            raise

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def _require(self) -> Any:
        if self._client is None:
            raise RuntimeError("RedisTaskQueue not initialized; call await queue.init().")
        return self._client

    def lock_key(self, key: str) -> str:
        return f"{self._prefix}:lock:{key}"

    async def enqueue(self, payload: dict[str, object]) -> None:
        data = json.dumps(payload)
        if key := payload.get("dispatch_key"):
            await self._require().eval(
                _PUBLISH_LUA, 2, self.stream, self.stream + ":dispatch", key, data
            )
        else:
            await self._require().xadd(self.stream, {"payload": data})

    async def dequeue(self, timeout_sec: float = 1.0) -> dict[str, object] | None:
        """Legacy destructive API only. Workers use reserve and explicit ack."""
        d = await self.reserve("legacy", timeout_sec=timeout_sec)
        return d.copy_payload() if d and await self.ack(d) else None

    async def reserve(
        self, consumer: str, *, timeout_sec: float = 1.0, ttl_sec: float = 120
    ) -> Delivery | None:
        if ttl_sec <= 0:
            raise ValueError("Lease TTL must be positive")
        client = self._require()
        # One bounded scan per poll preserves progress even during a continuous burst.
        self._cursor, entries, *_deleted = await client.xautoclaim(
            self.stream, self.group, consumer, math.ceil(ttl_sec * 1000), self._cursor, count=1
        )
        if not entries:
            streams = await client.xreadgroup(
                self.group,
                consumer,
                {self.stream: ">"},
                count=1,
                block=math.ceil(timeout_sec * 1000) if timeout_sec > 0 else None,
            )
            if not streams:
                return None
            entries = streams[0][1]
        message_id, fields = entries[0]
        payload = json.loads(fields["payload"])
        d = Delivery(message_id, payload, consumer, uuid.uuid4().hex, ttl_sec)
        # Contention leaves the delivery pending. Never discard or acknowledge it.
        return d if await self._receipt("reserve", d) else None

    async def _receipt(self, op: str, d: Delivery) -> bool:
        result = await self._require().eval(
            _RECEIPT_LUA,
            3,
            self.stream,
            self.lock_key(d.lock_key),
            self.stream + ":dispatch",
            op,
            self.group,
            d.message_id,
            d.consumer,
            d.lease_token,
            math.ceil(d.ttl_sec * 1000),
            d.payload.get("dispatch_key", ""),
        )
        return bool(result)

    async def renew(self, delivery: Delivery) -> bool:
        return await self._receipt("renew", delivery)

    async def ack(self, delivery: Delivery) -> bool:
        return await self._receipt("ack", delivery)

    async def acquire_lock(self, key: str, owner: str, ttl_sec: int = 60) -> bool:
        ok = await self._require().set(self.lock_key(key), owner, nx=True, px=ttl_sec * 1000)
        return bool(ok)

    async def release_lock(self, key: str, owner: str) -> None:
        await self._require().eval(_RELEASE_LOCK_LUA, 1, self.lock_key(key), owner)

    async def allow_request(self, bucket: str, limit: int, window_sec: int) -> bool:
        now_ms = int(time.time() * 1000)
        allowed = await self._require().eval(
            _SLIDING_WINDOW_LUA,
            1,
            f"{self._prefix}:rl:{bucket}",
            now_ms,
            window_sec * 1000,
            limit,
            f"{now_ms}-{uuid.uuid4().hex[:6]}",
        )
        return bool(allowed)
