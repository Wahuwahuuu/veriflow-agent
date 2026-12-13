"""Real process death, at-least-once delivery and externally counted model requests."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
import time
import uuid

import psycopg
import pytest

from veriflow.llm.prompts import SYSTEM_SELFTEST_PROMPT
from veriflow.protocols import Delivery, LeaseLost
from veriflow.queue.redis_queue import RedisTaskQueue
from veriflow.schemas import RunMode, RunRecord, TaskStatus
from veriflow.store.postgres_store import PostgresStateStore

# Redis expiry uses wall time. WSL clock corrections exceeded the slack of a
# 1.8 s test lease. Six seconds leaves four seconds after each heartbeat.
TTL = 6.0
TASK_ID = "smoke/merge_intervals"
EXPECTED = ["0:generate", "0:self_test", "1:self_test", "1:repair", "2:self_test", "3:blind_verify"]
CALLS = ["0:generate", "0:self_test", "1:repair"]
ANSWERS = {
    "0:generate": "def task_func(intervals):\n    return list(intervals)",
    "0:self_test": """import unittest
class TestPublic(unittest.TestCase):
    def test_merge(self):
        self.assertEqual(task_func([(1,3), (2,5)]), [(1,5)])
""",
    "1:repair": """def task_func(intervals):
    out=[]
    for lo,hi in sorted(intervals):
        if out and lo <= out[-1][1]:
            out[-1]=(out[-1][0],max(hi,out[-1][1]))
        else:
            out.append((lo,hi))
    return out
""",
}


async def eventually(check, timeout=20):
    async with asyncio.timeout(timeout):
        while True:
            if result := await check():
                return result
            await asyncio.sleep(0.03)


async def docker(*args):
    p = await asyncio.create_subprocess_exec("docker", *args, stdout=asyncio.subprocess.PIPE)
    out, _ = await asyncio.wait_for(p.communicate(), timeout=10)
    assert p.returncode == 0
    return out.decode().strip()


@pytest.mark.parametrize(
    "point",
    ["0:generate", "0:self_test", "1:self_test", "1:repair", "3:blind_verify", "heartbeat", "loss"],
)
async def test_worker_recovery(infra, point):
    prefix = infra.queue_key()
    rid = "kill-" + uuid.uuid4().hex
    job = {"run_id": rid, "task_id": TASK_ID, "dispatch_key": f"{rid}:{TASK_ID}"}
    queue = RedisTaskQueue(infra.cfg.veriflow_redis_url, queue_key=prefix)
    store = PostgresStateStore(infra.dsn)
    await queue.init()
    await store.init()
    r = queue._require()
    lock = queue.lock_key(job["dispatch_key"])
    calls = []
    processes = []

    async def respond(reader, writer):
        try:
            messages = json.loads(await reader.readline())
            if messages[0]["content"] == SYSTEM_SELFTEST_PROMPT:
                kind = "0:self_test"
            elif "## Agent-generated Public Self-Tests" in messages[-1]["content"]:
                kind = "1:repair"
            else:
                kind = "0:generate"
            calls.append(kind)  # no deduplication, independent of workers and SQL
            writer.write(json.dumps(ANSWERS[kind]).encode() + b"\n")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(respond, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]

    async def spawn(name):
        allow = (
            "PATH",
            "HOME",
            "LANG",
            "VERIFLOW_PG_HOST_PORT",
            "VERIFLOW_REDIS_HOST_PORT",
            "VERIFLOW_SANDBOX_IMAGE",
        )
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-B",
            "-m",
            "tests.chaos_worker",
            infra.schema,
            prefix,
            name,
            point,
            str(port),
            str(TTL),
            env={k: os.environ[k] for k in allow if k in os.environ},
        )
        processes.append(proc)
        return proc

    async def event(key):
        return await eventually(lambda: r.get(f"{prefix}:{key}"))

    async def pending():
        entries = await r.xpending_range(queue.stream, queue.group, "-", "+", 2)
        assert len(entries) == 1
        return entries[0]

    async def leaked():
        ids = []
        for name in ("A", "B"):
            pool = await r.get(f"{prefix}:pool:{name}")
            if pool:
                lines = await docker(
                    "ps",
                    "-aq",
                    "--filter",
                    "label=veriflow.managed=true",
                    "--filter",
                    f"label=veriflow.pool_id={pool}",
                )
                ids.extend(lines.splitlines())
        return ids

    try:
        await store.create_run(
            RunRecord(
                run_id=rid,
                model_name="fixture",
                mode=RunMode.HARNESS,
                status="queued",
                config_json={"task_ids": [TASK_ID], "max_steps": 4},
            )
        )
        await queue.enqueue(job)
        a = await spawn("A")
        if point == "loss":
            cid = await event("executing")

            async def running():
                return json.loads(await docker("inspect", "--format", "{{json .ExecIDs}}", cid))

            await eventually(running)
        else:
            assert await event("paused") == ("0:generate" if point == "heartbeat" else point)
        before = await store.list_steps(rid)
        snapshot = await store.get_task(rid, TASK_ID)
        assert snapshot and snapshot.worker_id == "A"
        labels = [f"{s.step_idx}:{s.phase.value}" for s in before]
        assert labels == EXPECTED[: len(labels)]
        if point == "loss":
            assert labels == EXPECTED[:2]
        elif point != "heartbeat":
            assert labels[-1] == point
        if point == "3:blind_verify":
            assert (await store.get_run(rid)).status == "completed"
        else:
            assert (await store.get_run(rid)).status == "running"
        initial = await pending()
        assert initial["consumer"] == "A" and initial["times_delivered"] == 1
        old = Delivery(initial["message_id"], job, "A", await r.get(lock), TTL)
        assert old.lease_token and await r.pttl(lock) > 0
        committed = [label for label in labels if label in CALLS]
        assert calls == committed
        prefix_count = len(calls)
        if point == "heartbeat":
            peer = await spawn("B")
            await event("polling:B")

            async def server_time():
                seconds, micros = await r.time()
                return seconds + micros / 1_000_000

            start = time.monotonic()
            server_start = await server_time()
            async with asyncio.timeout(30):
                while True:
                    entry = await pending()
                    assert entry["consumer"] == "A" and entry["times_delivered"] == 1
                    assert await r.pttl(lock) > 0
                    assert not await r.exists(prefix + ":takeover")
                    elapsed = time.monotonic() - start
                    redis_elapsed = await server_time() - server_start
                    if min(elapsed, redis_elapsed) > 2 * TTL:
                        break
                    await asyncio.sleep(0.1)
            peer.terminate()
            assert await asyncio.wait_for(peer.wait(), 15) == 0
            assert await event("processed:B") == "0"
            await r.set(prefix + ":go:paused", 1)
            winner = a
            evidence = f"A retained >2 TTL (monotonic={elapsed:.2f}s, Redis={redis_elapsed:.2f}s); deliveries=1"
        else:
            if point == "loss":
                start = time.monotonic()
                await queue.release_lock(old.lock_key, old.lease_token)
                await eventually(lambda: r.get(prefix + ":cancelled"), timeout=6)
                cancel_ms = (time.monotonic() - start) * 1000
                assert await asyncio.wait_for(a.wait(), 15) == 0
                assert await event("processed:A") == "0"
                evidence = f"Docker cancelled={cancel_ms:.0f}ms; stale write+ack denied"
            else:
                os.kill(a.pid, signal.SIGKILL)
                assert await asyncio.wait_for(a.wait(), 10) == -signal.SIGKILL
                assert await r.pttl(lock) > 0  # no finally or release on SIGKILL
                assert not await queue.reserve("early", timeout_sec=0, ttl_sec=TTL)
                evidence = "SIGKILL=-9"

            async def expired():
                return (
                    not await r.exists(lock)
                    and (await pending())["time_since_delivered"] >= TTL * 1000
                )

            await eventually(expired, timeout=4 * TTL)
            assert not await queue.ack(old)
            winner = await spawn("B")
            assert await event("takeover") == "2"
            entry = await pending()
            assert entry["message_id"] == old.message_id
            assert entry["consumer"] == "B" and entry["times_delivered"] == 2
            assert calls == committed and await store.list_steps(rid) == before
            assert not await queue.renew(old) and not await queue.ack(old)
            with pytest.raises(LeaseLost):
                await store.commit_checkpoint(snapshot, before[0], epoch=1)
            with pytest.raises(LeaseLost):
                await store.finalize_run_if_ready(rid, task_id=TASK_ID, epoch=1)
            await r.set(prefix + ":go:takeover", 1)
            evidence += "; same ID A->B, epoch=2"
        assert await asyncio.wait_for(winner.wait(), 25) == 0
        result = await event("processed:A" if point == "heartbeat" else "processed:B")
        if result != "1":
            print(
                "Response history",
                calls,
                [(s.step_idx, s.phase.value) for s in await store.list_steps(rid)],
            )
        assert result == "1"
        rows = await store.list_steps(rid)
        assert [f"{s.step_idx}:{s.phase.value}" for s in rows] == EXPECTED
        assert rows[: len(before)] == before
        assert not rows[2].passed and rows[4].passed and rows[5].passed
        assert calls == CALLS and not set(committed).intersection(calls[prefix_count:])
        async with await psycopg.AsyncConnection.connect(infra.dsn) as conn:
            counts = await (
                await conn.execute(
                    """SELECT count(*), count(DISTINCT idempotency_key),
                          count(DISTINCT (run_id,task_id,step_idx,phase))
                   FROM step_traces WHERE run_id=%s""",
                    (rid,),
                )
            ).fetchone()
        assert counts == (6, 6, 6)
        task = await store.get_task(rid, TASK_ID)
        run = await store.get_run(rid)
        assert task.status == TaskStatus.SUCCEEDED and task.final_passed
        assert task.worker_id == ("A" if point in {"heartbeat", "3:blind_verify"} else "B")
        assert task.total_latency_ms >= snapshot.total_latency_ms > 0
        assert (task.total_prompt_tokens, task.total_completion_tokens) == (300, 150)
        assert run.status == "completed" and run.metrics_json == {
            "pass_rate": 1.0,
            "total_tokens": 450,
            "total_cost_usd": 0.0003,
            "avg_latency_ms": task.total_latency_ms,
            "failure_breakdown": {"NONE": 1},
        }
        assert (await r.xpending(queue.stream, queue.group))["pending"] == 0
        assert await r.xlen(queue.stream) == 0
        assert not await r.exists(lock, queue.stream + ":dispatch")
        assert not await leaked()
        print(
            f"{point} | {evidence} | calls={prefix_count}+{len(calls) - prefix_count}, repeats=0 | rows/keys/slots={counts} | PEL=0 completed tokens=450 leaks=0"
        )
    finally:
        for proc in processes:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
        server.close()
        await server.wait_closed()
        # Clean up only this test's two labelled pools, even if an assertion failed.
        ids = await leaked()
        if ids:
            await docker("rm", "-f", *ids)
        await queue.close()
        await store.close()
