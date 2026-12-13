"""Run the same fencing, conflict and aggregation cases against both backends."""

import asyncio
import sqlite3

import pytest

from tests.middleware import LIVE
from veriflow.protocols import CheckpointConflict, CheckpointStore, LeaseLost
from veriflow.schemas import RunMode, RunRecord, StepPhase, StepTrace, TaskRecord, TaskStatus
from veriflow.store.checkpoints import Transaction
from veriflow.store.postgres_store import PostgresStateStore
from veriflow.store.sqlite_store import SQLITE_DDL, SQLiteStateStore


@pytest.fixture(params=["sqlite", "postgres"] if LIVE else ["sqlite"])
async def store(request, tmp_path):
    if request.param == "postgres":
        db = PostgresStateStore(request.getfixturevalue("infra").dsn)
    else:
        db = SQLiteStateStore(tmp_path / "state.db")
    await db.init()
    try:
        assert isinstance(db, CheckpointStore)
        yield db
    finally:
        await db.close()


def task(run, tid="a"):
    return TaskRecord(
        task_exec_id=f"{run}:{tid}", run_id=run, task_id=tid, status=TaskStatus.RUNNING
    )


def trace(t):
    return StepTrace(
        run_id=t.run_id,
        task_id=t.task_id,
        step_idx=0,
        phase=StepPhase.GENERATE,
        code_snapshot="def f(): pass",
        idempotency_key=f"{t.task_exec_id}/0",
        prompt_tokens=19,
    )


async def create(store, run, ids=("a",)):
    await store.create_run(
        RunRecord(
            run_id=run,
            mode=RunMode.HARNESS,
            model_name="fake",
            status="queued",
            config_json={"task_ids": list(ids)},
        )
    )
    return task(run)


async def test_atomic_duplicate_and_conflicting_payload(store):
    t = await create(store, "dup")
    epoch = await store.claim_task(t)
    t.total_prompt_tokens = 19
    t.total_cost_usd = 0.0001
    tr = trace(t)
    first = await store.commit_checkpoint(t, tr, epoch=epoch)
    t.total_prompt_tokens = 38
    t.total_cost_usd *= 2
    assert await store.commit_checkpoint(t, tr, epoch=epoch) == first
    for patch in [{"code_snapshot": "different"}, {"idempotency_key": "other"}, {"step_idx": 2}]:
        with pytest.raises(CheckpointConflict):
            await store.commit_checkpoint(t, tr.model_copy(update=patch), epoch=epoch)
    assert len(await store.list_steps(t.run_id)) == 1
    assert await store.get_task(t.run_id, t.task_id) == first


async def test_transaction_rolls_back_trace_and_usage(store, monkeypatch):
    t = await create(store, "rollback")
    await store.upsert_task(t)
    original = Transaction.execute

    async def fault(self, statement, *params):
        if statement.startswith("UPDATE tasks SET status"):
            raise RuntimeError("fault after insert")
        return await original(self, statement, *params)

    monkeypatch.setattr(Transaction, "execute", fault)
    t.total_prompt_tokens = 19
    with pytest.raises(RuntimeError, match="fault after insert"):
        await store.commit_checkpoint(t, trace(t))
    assert await store.list_steps(t.run_id) == []
    assert (await store.get_task(t.run_id, t.task_id)).total_prompt_tokens == 0


async def test_stale_epoch_cannot_commit_or_finalize(store):
    t = await create(store, "fence")
    a = await store.claim_task(t)

    async def lost():
        return False

    with pytest.raises(LeaseLost):
        await store.claim_task(t, owns_lease=lost)
    b = await store.claim_task(t)
    assert (a, b) == (1, 2)
    for stale in (None, 0, a):
        with pytest.raises(LeaseLost):
            await store.commit_checkpoint(t, trace(t), epoch=stale)
    with pytest.raises(LeaseLost):
        await store.finalize_run_if_ready(t.run_id, task_id="a", epoch=a)
    with pytest.raises(CheckpointConflict):
        await store.finalize_run_if_ready(t.run_id, task_id="a", epoch=b)
    with pytest.raises(LeaseLost):
        await store.record_step(trace(t))
    assert await store.list_steps(t.run_id) == []
    await store.commit_checkpoint(t, trace(t), epoch=b)


async def test_run_waits_for_all_expected_ids_and_serializes_finishers(store):
    first = await create(store, "parallel", ("a", "b", "c"))

    async def finish(t, passed):
        epoch = await store.claim_task(t)
        t.status = TaskStatus.SUCCEEDED if passed else TaskStatus.FAILED
        t.final_passed = passed
        t.total_prompt_tokens = 19
        t.total_latency_ms = 100
        await store.commit_checkpoint(t, trace(t), epoch=epoch)

    await finish(first, True)
    partial = await store.finalize_run_if_ready(first.run_id)
    assert partial.status == "running" and not partial.metrics_json
    with pytest.raises(ValueError, match="Unexpected"):
        await store.claim_task(task(first.run_id, "outside"))
    await asyncio.gather(
        finish(task(first.run_id, "b"), False), finish(task(first.run_id, "c"), True)
    )
    complete = await store.get_run(first.run_id)
    assert complete.status == "completed"
    assert complete.metrics_json["pass_rate"] == 0.6667
    assert complete.metrics_json["total_tokens"] == 57
    assert await store.finalize_run_if_ready(first.run_id) == complete


async def test_migrate_existing_sqlite_file(tmp_path):
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as raw:
        raw.executescript(SQLITE_DDL.replace("    lease_epoch INTEGER NOT NULL DEFAULT 0,\n", ""))
        assert "lease_epoch" not in {r[1] for r in raw.execute("PRAGMA table_info(tasks)")}
    db = SQLiteStateStore(path)
    await db.init()
    try:
        t = await create(db, "migrated")
        assert await db.claim_task(t) == 1
    finally:
        await db.close()


async def test_postgres_migration_keeps_an_existing_task_and_is_repeatable(infra):
    import psycopg
    from psycopg import sql

    from tests.middleware import SCHEMA, Middleware

    old = Middleware(infra.cfg, infra.schema + "_upgrade")
    identifier = sql.Identifier(old.schema)
    original = SCHEMA.read_text().replace(
        "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS lease_epoch BIGINT NOT NULL DEFAULT 0;", ""
    )
    with psycopg.connect(infra.cfg.veriflow_database_url) as conn:
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(identifier))
        conn.execute(sql.SQL("SET LOCAL search_path TO {}, public").format(identifier))
        conn.execute(original)
        conn.execute("INSERT INTO runs(run_id,mode,model_name) VALUES ('old','harness','fixture')")
        conn.execute("""INSERT INTO tasks(task_exec_id,run_id,task_id,status,final_code)
                        VALUES ('old:a','old','a','RUNNING','retained')""")
        assert conn.execute(
            "SELECT count(*) FROM information_schema.columns WHERE table_schema=%s AND table_name='tasks' AND column_name='lease_epoch'",
            (old.schema,),
        ).fetchone() == (0,)
    try:
        for epoch in [1, 2]:
            db = PostgresStateStore(old.dsn, schema_path=SCHEMA)
            await db.init()
            try:
                assert (await db.get_task("old", "a")).final_code == "retained"
                assert await db.claim_task(task("old")) == epoch
            finally:
                await db.close()
    finally:
        with psycopg.connect(infra.cfg.veriflow_database_url) as conn:
            conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(identifier))


async def test_racing_commits_serialize_payload_and_usage(store):
    t = await create(store, "same-slot")
    epoch = await store.claim_task(t)

    async def save(tokens):
        record = t.model_copy(update={"total_prompt_tokens": tokens})
        step = trace(t).model_copy(update={"prompt_tokens": tokens})
        return await store.commit_checkpoint(record, step, epoch=epoch)

    results = await asyncio.gather(save(19), save(41), return_exceptions=True)
    assert sum(isinstance(x, CheckpointConflict) for x in results) == 1
    winner = await store.get_task(t.run_id, t.task_id)
    assert winner in results
    steps = await store.list_steps(t.run_id)
    assert len(steps) == 1 and steps[0].prompt_tokens == winner.total_prompt_tokens
    assert await save(winner.total_prompt_tokens) == winner
