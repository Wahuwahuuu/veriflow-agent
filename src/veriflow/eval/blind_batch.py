"""One isolated cohort. No API, UI, provider bodies or intermediate scores."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from veriflow.eval.blind_plan import runs, schedule
from veriflow.eval.blind_retrieval import Picks, batches
from veriflow.eval.blind_summary import summarize
from veriflow.eval.report import audit_arm, require
from veriflow.harness.engine import HarnessEngine
from veriflow.llm.budget import BatchBudget
from veriflow.rsi.cycle import accounting, ensure_run
from veriflow.schemas import BenchmarkTask, FailureCategory, RunRecord, TaskStatus
from veriflow.store.sqlite_store import SQLiteStateStore


class BlindCheckpoints(SQLiteStateStore):
    """Private, owner-only checkpoint file. Only an aggregate can leave this process."""

    async def init(self) -> None:
        await super().init()
        conn = self._require_conn()
        await conn.execute("PRAGMA secure_delete=ON")
        await conn.execute("PRAGMA synchronous=FULL")
        await conn.execute(
            "CREATE TABLE IF NOT EXISTS blind_release(id INTEGER PRIMARY KEY CHECK(id=1),summary TEXT NOT NULL)"
        )

    async def released(self) -> dict[str, Any] | None:
        async with self._transaction() as tx:
            row = await tx.one("SELECT summary FROM blind_release WHERE id=1")
            return json.loads(row["summary"]) if row else None

    async def seal(self, summary: dict[str, Any], n: int) -> None:
        async with self._transaction() as tx:
            for table in (
                "experiences",
                "experience_injections",
                "retrieval_snapshots",
                "gate_audits",
                "experience_versions",
            ):
                require(not await tx.one(f"SELECT 1 FROM {table} LIMIT 1"), "Blind bank write")
            score = await tx.one("""SELECT count(*) AS n, sum(length(code_snapshot||code_diff||stderr_raw||stderr_compact||error_signature)
               +prompt_tokens+completion_tokens+raw_stderr_chars+compact_stderr_chars) AS private
               FROM step_traces WHERE phase='blind_verify'""")
            require(
                score["n"] == n and score["private"] == 0, "Unsafe blind trace or incomplete cohort"
            )
            require(
                not await tx.one("SELECT 1 FROM tasks WHERE final_passed IS NULL LIMIT 1"),
                "Unscored run",
            )
            await tx.execute("UPDATE tasks SET final_code='',circuit_reason=NULL")
            await tx.execute(
                """UPDATE step_traces SET code_snapshot='',code_diff='',stderr_raw='',stderr_compact='',error_signature=''"""
            )
            await tx.execute(
                "INSERT INTO blind_release VALUES (1,?)",
                json.dumps(summary, allow_nan=False, sort_keys=True),
            )
        await self._require_conn().execute("PRAGMA wal_checkpoint(TRUNCATE)")


async def register(db: BlindCheckpoints, records: list[RunRecord], budget: BatchBudget) -> None:
    existing = await db.list_runs()
    require(
        {r.run_id for r in existing} <= {r.run_id for r in records} and not await db.released(),
        "Unexpected existing run",
    )
    for r in records:
        await ensure_run(db, r)
        # Reconcile any earlier committed calls. A charge with no checkpoint is never replayed.
        await audit_arm(db, r, budget)


async def dispatch(
    db: BlindCheckpoints,
    harness: HarnessEngine,
    tasks: list[BenchmarkTask],
    picked: Picks,
    budget: BatchBudget,
    policy: str,
) -> None:
    records = runs(tasks, policy)
    expected = {(r.run_id, t.task_id) for r in records[2:] for t in tasks}
    require(set(picked) == expected, "Missing a frozen selection")
    completed = {
        (r.run_id, t.task_id)
        for r in records
        for t in await db.list_tasks(r.run_id)
        if t.final_passed is not None
    }
    slots = asyncio.Semaphore(2)
    failures: list[Exception] = []

    async def solve(run: RunRecord, task: BenchmarkTask) -> None:
        key = (run.run_id, task.task_id)
        async with slots:
            if failures or key in completed:
                return
            try:
                choices = picked.get(key, [])
                require(
                    len(choices) <= 3
                    and all(
                        x.active
                        and x.source_task_id != task.task_id
                        and x.version_tag == run.rsi_version
                        for x in choices
                    ),
                    "Invalid selection",
                )
                outcome = await harness.execute_task(
                    run_id=run.run_id, task=task, mode=run.mode, max_steps=4, experiences=choices
                )
                require(
                    outcome.status in (TaskStatus.SUCCEEDED, TaskStatus.FAILED)
                    and outcome.final_passed is not None
                    and outcome.failure_category != FailureCategory.SANDBOX_ERROR,
                    "Unscored outcome",
                )
                completed.add(key)
                print(
                    f"PROGRESS completed={len(completed)} calls={len(budget.charges)} held_or_settled_usd={budget.estimated_usd:.6f}",
                    flush=True,
                )
            except Exception as exc:
                failures.append(exc)
                budget.pause()

    await asyncio.gather(*(solve(r, t) for r, t in schedule(records, tasks)))
    if failures:
        raise failures[0]


async def release(
    db: BlindCheckpoints,
    tasks: list[BenchmarkTask],
    budget: BatchBudget,
    retrieval: dict[str, Any],
    policy: str,
) -> dict[str, Any]:
    expected = runs(tasks, policy)
    records = await db.list_runs()
    require(
        len(records) == 4 and all(r.status == "completed" for r in records), "Incomplete cohort"
    )
    keys = set(batches(tasks)) | {f"recall/m5b-shadow/{t.task_id}/rerank" for t in tasks}
    arms = []
    for run in expected:
        await ensure_run(db, run)
        stored = next(x for x in records if x.run_id == run.run_id)
        arms.append(await audit_arm(db, stored, budget))
        for trace in await db.list_steps(run.run_id):
            if trace.prompt_tokens:
                keys.add(f"{run.run_id}/{trace.task_id}/{trace.step_idx}/{trace.phase.value}")
    ledger = accounting(budget, keys)
    require(
        all(
            c.model
            == (
                "text-embedding-v4"
                if c.key.startswith("queries/")
                else "qwen3-rerank"
                if c.key.startswith("recall/")
                else "qwen-plus"
            )
            for c in budget.charges
        ),
        "Unexpected provider",
    )
    report = summarize(arms, [t.task_id for t in tasks], ledger, retrieval, policy)
    await db.seal(report, 4 * len(tasks))
    return report
