"""Exercise queued API submissions, restarts and in-flight cancellation."""

import asyncio

import httpx
import pytest

from tests.conftest import ScriptedLLMProvider
from tests.middleware import LIVE
from veriflow.api.app import create_app
from veriflow.eval.dataset import get_builtin_smoke_tasks
from veriflow.queue.memory_queue import InMemoryTaskQueue
from veriflow.queue.redis_queue import RedisTaskQueue
from veriflow.runtime import build_runtime
from veriflow.schemas import RunMode, RunRecord
from veriflow.store.postgres_store import PostgresStateStore
from veriflow.worker.main import run_worker_loop


@pytest.mark.parametrize("live", [False, True] if LIVE else [False])
async def test_reconcile_partial_enqueue_and_aggregate_after_restart(
    local_settings, monkeypatch, request, live
):
    queue = InMemoryTaskQueue()
    db = None
    if live:
        env = request.getfixturevalue("infra")
        db = PostgresStateStore(env.dsn)
        queue = RedisTaskQueue(env.cfg.veriflow_redis_url, queue_key=env.queue_key())
    llm = ScriptedLLMProvider(["def task_func(*args): return None"] * 2)
    rt = build_runtime(local_settings, queue_override=queue, store_override=db, llm_override=llm)
    app = create_app(runtime=rt)
    ids = [t.task_id for t in get_builtin_smoke_tasks()[:2]]
    sent = []
    enqueue = queue.enqueue

    async def partial(payload):
        sent.append(payload)
        if len(sent) == 2:
            raise ConnectionError("second publish interrupted")
        await enqueue(payload)

    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            monkeypatch.setattr(queue, "enqueue", partial)
            with pytest.raises(ConnectionError):
                await client.post(
                    "/api/v1/runs",
                    json={"task_ids": ids, "execute_inline": False, "mode": "zero_shot"},
                )
        rid = sent[0]["run_id"]
        assert (await rt.store.get_run(rid)).status == "queued"
    monkeypatch.setattr(queue, "enqueue", enqueue)
    # Two restarts cannot multiply the outstanding messages.
    for _ in range(2):
        async with app.router.lifespan_context(app):
            assert not llm.calls
    for n in (1, 2):
        assert (
            await asyncio.wait_for(
                run_worker_loop(rt, max_jobs=1, worker_id=f"owner-{n}"), timeout=10
            )
            == 1
        )
        async with app.router.lifespan_context(app):
            run = await rt.store.get_run(rid)
            completed = await rt.store.list_tasks(rid)
            assert len(completed) == n
            assert {task.worker_id for task in completed} == {f"owner-{i}" for i in range(1, n + 1)}
            assert run.status == ("running" if n == 1 else "completed")
            if n == 2:
                assert run.metrics_json["total_tokens"] == 300
                assert run.metrics_json["pass_rate"] == 0.0
                assert await queue.reserve("other", timeout_sec=0) is None
    assert len(llm.calls) == 2


@pytest.mark.parametrize("failure", ["revoked", "disconnected", "timeout"])
async def test_lease_loss_cancels_inflight_call_and_keeps_pending(local_settings, failure):
    task = get_builtin_smoke_tasks()[0]
    started = asyncio.Event()
    cancelled = asyncio.Event()

    class BlockingLLM:
        async def complete(self, *args, **kwargs):
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise

    class LoseLease(InMemoryTaskQueue):
        async def renew(self, d):
            if d.consumer == "first" and started.is_set():
                if failure == "timeout":
                    await asyncio.Event().wait()
                if failure == "disconnected":
                    raise ConnectionError("renewal interrupted")
                return False
            return await super().renew(d)

    queue = LoseLease()
    rt = build_runtime(local_settings, queue_override=queue, llm_override=BlockingLLM())
    await rt.store.init()
    await rt.store.create_run(
        RunRecord(
            run_id="loss",
            mode=RunMode.ZERO_SHOT,
            model_name="fake",
            config_json={"task_ids": [task.task_id]},
        )
    )
    await rt.store.close()
    await queue.enqueue({"run_id": "loss", "task_id": task.task_id})
    assert (
        await asyncio.wait_for(
            run_worker_loop(rt, worker_id="first", max_jobs=1, lease_ttl_sec=0.3), timeout=3
        )
        == 0
    )
    assert started.is_set() and cancelled.is_set()
    await rt.store.init()
    try:
        assert await rt.store.list_steps("loss") == []
        assert (await rt.store.get_run("loss")).status == "running"
    finally:
        await rt.store.close()
    # The first provider saw an in-flight request but no result was committed.
    # Redelivery must issue it again, and only the completed response is metered.
    llm = ScriptedLLMProvider(["def task_func(intervals): return intervals"])
    retry = build_runtime(local_settings, queue_override=queue, llm_override=llm)
    assert (
        await asyncio.wait_for(
            run_worker_loop(retry, worker_id="retry", max_jobs=1, lease_ttl_sec=1), timeout=5
        )
        == 1
    )
    assert len(llm.calls) == 1 and await queue.reserve("other", timeout_sec=0) is None
    await retry.store.init()
    try:
        run = await retry.store.get_run("loss")
        assert run.status == "completed" and run.metrics_json["total_tokens"] == 150
        assert len(await retry.store.list_steps("loss")) == 2
    finally:
        await retry.store.close()


async def test_startup_failure_closes_both_middleware_clients(local_settings):
    from unittest.mock import AsyncMock

    rt = build_runtime(local_settings, llm_override=ScriptedLLMProvider([]))
    rt.queue = AsyncMock()
    rt.store = AsyncMock()
    rt.sandbox = AsyncMock()
    rt.sandbox.start.side_effect = RuntimeError("prewarm failed")
    with pytest.raises(RuntimeError, match="prewarm failed"):
        await rt.startup()
    rt.sandbox.stop.assert_awaited_once()
    rt.queue.close.assert_awaited_once()
    rt.store.close.assert_awaited_once()


async def test_legacy_store_is_inline_only(local_settings):
    from veriflow.harness.engine import HarnessEngine
    from veriflow.sandbox.local import LocalSubprocessSandbox
    from veriflow.store.sqlite_store import SQLiteStateStore

    db = SQLiteStateStore(local_settings.veriflow_sqlite_path)
    await db.init()
    sandbox = LocalSubprocessSandbox()
    await sandbox.start()
    try:

        class Legacy:
            get_run = db.get_run
            get_task = db.get_task
            list_steps = db.list_steps
            upsert_task = db.upsert_task
            record_step = db.record_step

        llm = ScriptedLLMProvider(["def task_func(xs): return []"])
        engine = HarnessEngine(settings=local_settings, store=Legacy(), sandbox=sandbox, llm=llm)
        await db.create_run(RunRecord(run_id="old", mode=RunMode.ZERO_SHOT, model_name="fake"))
        args = dict(run_id="old", task=get_builtin_smoke_tasks()[0], mode=RunMode.ZERO_SHOT)
        with pytest.raises(TypeError, match="Fenced"):
            await engine.execute_task(**args, epoch=1)
        await engine.execute_task(**args)
        assert len(llm.calls) == 1 and len(await db.list_steps("old")) == 2
    finally:
        await sandbox.stop()
        await db.close()


def test_storage_settings_use_port_overrides_and_respect_explicit_urls(monkeypatch):
    from urllib.parse import urlsplit

    from veriflow.config import StorageSettings

    monkeypatch.delenv("VERIFLOW_DATABASE_URL", raising=False)
    monkeypatch.delenv("VERIFLOW_REDIS_URL", raising=False)
    cfg = StorageSettings(veriflow_pg_host_port=23456, veriflow_redis_host_port=23457)
    assert urlsplit(cfg.veriflow_database_url).port == 23456
    assert urlsplit(cfg.veriflow_redis_url).port == 23457
    pg = "postgresql://localhost:1111/local"
    redis = "redis://localhost:2222/0"
    cfg = StorageSettings(veriflow_database_url=pg, veriflow_redis_url=redis)
    assert cfg.veriflow_database_url == pg and cfg.veriflow_redis_url == redis


def test_wrong_compose_port_rejected_before_connecting(monkeypatch):
    from veriflow.store import compose

    monkeypatch.setattr(compose, "_compose", lambda *_: "127.0.0.1:99999")
    monkeypatch.setattr(compose.psycopg, "connect", lambda *_a, **_kw: pytest.fail("wrong target"))
    with pytest.raises(RuntimeError, match="loopback"):
        compose.verify_compose()


async def test_reconcile_old_interruption_outside_recent_history(local_settings):
    import sqlite3

    rt = build_runtime(local_settings)
    await rt.store.init()
    task = get_builtin_smoke_tasks()[0]
    try:
        for dispatch in ("queue", "inline"):
            await rt.store.create_run(
                RunRecord(
                    run_id=dispatch,
                    mode=RunMode.HARNESS,
                    model_name="fake",
                    status="queued",
                    config_json={"task_ids": [task.task_id], "max_steps": 4, "dispatch": dispatch},
                )
            )
    finally:
        await rt.store.close()
    with sqlite3.connect(local_settings.veriflow_sqlite_path) as db:
        db.executemany(
            """INSERT INTO runs (run_id,mode,model_name,status,created_at,updated_at)
               VALUES (?, 'harness', 'fake', 'completed', '2099-01-01', '2099-01-01')""",
            [(str(i),) for i in range(1001)],
        )
    db.close()
    app = create_app(runtime=rt)
    async with app.router.lifespan_context(app):
        assert (await rt.queue.dequeue(timeout_sec=0))["run_id"] == "queue"
        assert await rt.queue.dequeue(timeout_sec=0) is None
