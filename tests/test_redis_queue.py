"""Offline delivery contract and Redis 7 PEL semantics."""

import asyncio
from dataclasses import FrozenInstanceError, replace
from unittest.mock import AsyncMock

import pytest

from tests.middleware import LIVE
from veriflow.protocols import ReliableTaskQueue
from veriflow.queue.memory_queue import InMemoryTaskQueue
from veriflow.queue.redis_queue import RedisTaskQueue

JOB = {"run_id": "r", "task_id": "one", "dispatch_key": "r:one"}


@pytest.fixture(params=["memory", "redis"] if LIVE else ["memory"])
async def queue(request):
    if request.param == "redis":
        env = request.getfixturevalue("infra")
        q = RedisTaskQueue(env.cfg.veriflow_redis_url, queue_key=env.queue_key())
    else:
        q = InMemoryTaskQueue()
    await q.init()
    try:
        assert isinstance(q, ReliableTaskQueue)
        yield q
    finally:
        await q.close()


async def test_delivery_is_immutable_renewable_and_owner_specific(queue):
    await queue.enqueue(JOB)
    await queue.enqueue(JOB)
    d = await queue.reserve("worker", ttl_sec=1)
    assert d
    with pytest.raises(FrozenInstanceError):
        d.consumer = "other"
    with pytest.raises(TypeError):
        d.payload["task_id"] = "changed"
    for invalid in [replace(d, consumer="other"), replace(d, lease_token="wrong")]:
        assert not await queue.renew(invalid)
        assert not await queue.ack(invalid)
    assert await queue.renew(d)
    assert not await queue.reserve("other", timeout_sec=0, ttl_sec=1)
    assert await queue.ack(d)
    assert not await queue.ack(d)
    assert await queue.dequeue(timeout_sec=0) is None
    await queue.enqueue(JOB)
    assert await queue.dequeue(timeout_sec=0) == JOB


async def reclaim(queue, ttl):
    # Redis wall time can move backwards. Wait for actual eligibility instead
    # of assuming it tracks the process sleep interval exactly.
    async with asyncio.timeout(10):
        while True:
            if receipt := await queue.reserve("b", timeout_sec=0, ttl_sec=ttl):
                return receipt
            await asyncio.sleep(0.03)


async def test_reclaim_pending_same_message_with_fresh_token(queue):
    await queue.enqueue(JOB)
    d = await queue.reserve("a", ttl_sec=0.16)
    assert d
    b = await reclaim(queue, 0.16)
    assert b and b.message_id == d.message_id and b.lease_token != d.lease_token
    assert not await queue.renew(d)
    assert not await queue.ack(d)
    await queue.release_lock(d.lock_key, d.lease_token)
    assert await queue.renew(b)
    assert await queue.ack(b)


async def test_busy_lock_keeps_delivery_recoverable(queue):
    assert await queue.acquire_lock("r:one", "holder", ttl_sec=5)
    assert not await queue.acquire_lock("r:one", "holder")
    await queue.enqueue(JOB)
    assert await queue.reserve("a", timeout_sec=0, ttl_sec=0.1) is None
    await queue.release_lock("r:one", "holder")
    d = await reclaim(queue, 0.1)
    assert d and await queue.ack(d)
    assert await queue.allow_request("test-limit", 1, 10)
    assert not await queue.allow_request("test-limit", 1, 10)


async def test_scan_cursor_survives_empty_batch_and_deleted_ids():
    q = RedisTaskQueue("unused")
    client = AsyncMock()
    q._client = client
    client.xreadgroup.return_value = []
    client.xautoclaim.side_effect = [["42-0", [], ["1-0"]], ["0-0", [], []]]
    for _ in range(2):
        assert await q.reserve("test", timeout_sec=0) is None
    assert [c.args[4] for c in client.xautoclaim.await_args_list] == ["0-0", "42-0"]


async def test_redis7_renew_resets_idle_without_retries(infra):
    key = infra.queue_key()
    q = RedisTaskQueue(infra.cfg.veriflow_redis_url, queue_key=key)
    peer = RedisTaskQueue(infra.cfg.veriflow_redis_url, queue_key=key)
    await q.init()
    await peer.init()  # BUSYGROUP must be harmless
    client = q._require()

    async def pending():
        rows = await client.xpending_range(q.stream, q.group, "-", "+", 10)
        assert len(rows) == 1
        return rows[0]

    try:
        assert (await client.info("server"))["redis_version"].split(".")[0] == "7"
        await q.enqueue(JOB)
        d = await q.reserve("a", ttl_sec=6)
        async with asyncio.timeout(8):
            while (old := await pending())["time_since_delivered"] < 250:
                await asyncio.sleep(0.05)
        assert await q.renew(d)
        new = await pending()
        assert old["message_id"] == new["message_id"] == d.message_id
        assert old["consumer"] == new["consumer"] == "a"
        assert old["times_delivered"] == new["times_delivered"] == 1
        assert old["time_since_delivered"] >= 250
        assert new["time_since_delivered"] < old["time_since_delivered"]
        print(
            f"Redis XPENDING idle_ms={old['time_since_delivered']} -> {new['time_since_delivered']}, deliveries=1 -> 1, same owner and ID"
        )
        assert await client.pttl(q.lock_key(d.lock_key)) > 4000
        assert await peer.reserve("b", timeout_sec=0, ttl_sec=6) is None
        assert await q.ack(d)
        assert (await client.xpending(q.stream, q.group))["pending"] == 0
        assert not await client.exists(q.lock_key(d.lock_key), q.stream + ":dispatch")
        assert await client.xlen(q.stream) == 0
    finally:
        await peer.close()
        await q.close()


async def test_deleted_pending_entry_does_not_starve_new_work(infra):
    q = RedisTaskQueue(infra.cfg.veriflow_redis_url, queue_key=infra.queue_key())
    await q.init()
    try:
        await q.enqueue(JOB)
        d = await q.reserve("a", ttl_sec=0.1)
        await q._require().xdel(q.stream, d.message_id)
        assert not await q.renew(d)
        async with asyncio.timeout(10):
            while await q._require().exists(q.lock_key(d.lock_key)):
                await asyncio.sleep(0.03)
        await q.enqueue(JOB)
        recovered = await q.reserve("b", ttl_sec=0.1)
        assert recovered and recovered.message_id != d.message_id
        assert await q.ack(recovered)
        assert (await q._require().xpending(q.stream, q.group))["pending"] == 0
    finally:
        await q.close()


async def test_nested_metadata_is_snapshotted_and_read_only(queue):
    payload = {"args": [{"value": 1}]}
    await queue.enqueue(payload)
    payload["args"][0]["value"] = 99
    d = await queue.reserve("a")
    assert d.payload["args"][0]["value"] == 1
    with pytest.raises(TypeError):
        d.payload["args"][0]["value"] = 2
    assert d.lease_token not in repr(d)
    assert await queue.ack(d)
    await queue.enqueue(payload)
    assert await queue.dequeue() == payload


async def test_real_cursor_scans_past_ten_active_deliveries(infra):
    # COUNT 1 scans at most ten PEL entries per call. Age only the last entry.
    key = infra.queue_key()
    q = RedisTaskQueue(infra.cfg.veriflow_redis_url, queue_key=key)
    peer = RedisTaskQueue(infra.cfg.veriflow_redis_url, queue_key=key)
    await q.init()
    await peer.init()
    try:
        active = []
        for i in range(11):
            await q.enqueue({"run_id": "scan", "task_id": str(i)})
            active.append(await q.reserve("a", timeout_sec=0, ttl_sec=20))
        last = active.pop()
        await q.release_lock(last.lock_key, last.lease_token)
        await q._require().xclaim(
            q.stream, q.group, "a", 0, [last.message_id], idle=21_000, justid=True
        )
        assert await peer.reserve("b", timeout_sec=0, ttl_sec=20) is None
        assert peer._cursor != "0-0"
        claimed = await peer.reserve("b", timeout_sec=0, ttl_sec=20)
        assert claimed and claimed.message_id == last.message_id and await peer.ack(claimed)
        for delivery in active:
            assert await q.ack(delivery)
        assert (await q._require().xpending(q.stream, q.group))["pending"] == 0
    finally:
        await peer.close()
        await q.close()
