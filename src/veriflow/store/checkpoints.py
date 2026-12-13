"""Identical checkpoint and fencing rules for PostgreSQL and SQLite."""

from __future__ import annotations

import json
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from typing import Any

from veriflow.eval.summary import build_summary
from veriflow.protocols import CheckpointConflict, LeaseLost
from veriflow.schemas import RunRecord, StepPhase, StepTrace, TaskRecord, TaskStatus, utc_now

_TERMINAL = (TaskStatus.SUCCEEDED, TaskStatus.FAILED)
_TASK = "SELECT * FROM tasks WHERE run_id=? AND task_id=?"
_STEP = """SELECT * FROM step_traces WHERE idempotency_key=?
           OR (run_id=? AND task_id=? AND step_idx=? AND phase=?)"""


class Transaction:
    """The caller owns the connection and transaction lifetime."""

    def __init__(self, connection: Any, *, postgres: bool):
        self.connection = connection
        # Serialize claim/finalization without blocking FK KEY SHARE on the run.
        self.lock = " FOR NO KEY UPDATE" if postgres else ""

    async def execute(self, sql: str, *values: object) -> Any:
        if self.lock:
            sql = sql.replace("?", "%s")
        return await self.connection.execute(sql, values)

    async def one(self, sql: str, *values: object) -> Any:
        cursor = await self.execute(sql, *values)
        return await cursor.fetchone()

    async def insert(self, record: StepTrace | TaskRecord) -> bool:
        # Only schema-defined columns are interpolated. Lease metadata stays private.
        table = "tasks" if isinstance(record, TaskRecord) else "step_traces"
        fields = record.model_dump(mode="json")
        names = ",".join(fields)
        placeholders = ",".join("?" for _ in fields)
        row = await self.one(
            f"INSERT INTO {table} ({names}) VALUES ({placeholders}) "
            "ON CONFLICT DO NOTHING RETURNING 1",
            *fields.values(),
        )
        return row is not None


class CheckpointTransactions(ABC):
    @abstractmethod
    def _transaction(self) -> AbstractAsyncContextManager[Transaction]: ...

    @abstractmethod
    def _row_to_task(self, row: Any) -> TaskRecord: ...

    @abstractmethod
    def _row_to_step(self, row: Any) -> StepTrace: ...

    @abstractmethod
    def _row_to_run(self, row: Any) -> RunRecord: ...

    async def list_unfinished_runs(self) -> list[RunRecord]:
        """Startup reconciliation reads only open runs, independent of UI pagination."""
        async with self._transaction() as tx:
            rows = await (
                await tx.execute("SELECT * FROM runs WHERE status IN ('queued', 'running')")
            ).fetchall()
            return [self._row_to_run(row) for row in rows]

    async def _lock_run(self, tx: Transaction, run_id: str) -> RunRecord:
        row = await tx.one("SELECT * FROM runs WHERE run_id=?" + tx.lock, run_id)
        if row is None:
            raise ValueError("Missing run")
        return self._row_to_run(row)

    async def claim_task(
        self,
        task: TaskRecord,
        *,
        owns_lease: Callable[[], Awaitable[bool]] | None = None,
    ) -> int:
        async with self._transaction() as tx:
            run = await self._lock_run(tx, task.run_id)
            expected = run.config_json.get("task_ids")
            if expected is not None and task.task_id not in expected:
                raise ValueError("Unexpected queued task")
            await tx.insert(task)
            ids = task.run_id, task.task_id
            row = await tx.one(_TASK + tx.lock, *ids)
            if not row or row["task_exec_id"] != task.task_exec_id:
                raise CheckpointConflict("Task identity mismatch")
            # A delayed claimant must prove ownership AFTER waiting for row locks.
            if owns_lease is not None and not await owns_lease():
                raise LeaseLost("Lease expired while waiting to claim the task")
            epoch = int(row["lease_epoch"]) + 1
            await tx.execute(
                """UPDATE tasks SET lease_epoch=?,
                    worker_id=CASE WHEN status IN ('SUCCEEDED','FAILED') THEN worker_id ELSE ? END
                    WHERE run_id=? AND task_id=?""",
                epoch,
                task.worker_id,
                *ids,
            )
            if run.status == "queued":
                await tx.execute(
                    "UPDATE runs SET status='running',updated_at=? WHERE run_id=?",
                    utc_now().isoformat(),
                    run.run_id,
                )
            return epoch

    @staticmethod
    def _fence(row: Any, epoch: int | None) -> None:
        if row is None or row["lease_epoch"] != (epoch or 0):
            raise LeaseLost("Stale task execution epoch")

    async def _insert_step(self, tx: Transaction, trace: StepTrace) -> bool:
        if await tx.insert(trace):
            return True
        rows = await (
            await tx.execute(
                _STEP,
                trace.idempotency_key,
                trace.run_id,
                trace.task_id,
                trace.step_idx,
                trace.phase.value,
            )
        ).fetchall()
        # Same hash alone is insufficient: the logical slot and payload must both match.
        ignore = {"created_at", "sandbox_ms", "llm_ms", "ttft_ms"}
        if len(rows) != 1 or self._row_to_step(rows[0]).model_dump(
            exclude=ignore
        ) != trace.model_dump(exclude=ignore):
            raise CheckpointConflict("Conflicting step payload or idempotency key")
        return False

    async def commit_checkpoint(
        self, task: TaskRecord, trace: StepTrace | None = None, *, epoch: int | None = None
    ) -> TaskRecord:
        ids = task.run_id, task.task_id
        if trace is not None and (trace.run_id, trace.task_id) != ids:
            raise CheckpointConflict("Trace belongs to another task")
        async with self._transaction() as tx:
            # Always take the run lock first when aggregating two concurrent finishers.
            run = await self._lock_run(tx, task.run_id) if task.status in _TERMINAL else None
            row = await tx.one(_TASK + tx.lock, *ids)
            if row is None and epoch is None:
                await tx.insert(
                    TaskRecord(
                        task_exec_id=task.task_exec_id,
                        run_id=task.run_id,
                        task_id=task.task_id,
                        max_steps=task.max_steps,
                        created_at=task.created_at,
                    )
                )
                row = await tx.one(_TASK + tx.lock, *ids)
            self._fence(row, epoch)
            current = self._row_to_task(row)
            if current.task_exec_id != task.task_exec_id:
                raise CheckpointConflict("Task identity mismatch")
            if trace is not None and not await self._insert_step(tx, trace):
                return current
            if current.status in _TERMINAL:
                if trace is not None:
                    raise CheckpointConflict("Cannot append to a finished task")
                return current
            if trace is not None and trace.phase in (StepPhase.GENERATE, StepPhase.REPAIR):
                snapshot = await tx.one(
                    "SELECT rules_json FROM retrieval_snapshots WHERE run_id=? AND task_id=?", *ids
                )
                if snapshot:
                    for item in json.loads(snapshot["rules_json"]):
                        await tx.execute(
                            "INSERT INTO experience_injections(run_id,task_id,exp_id) VALUES(?,?,?) ON CONFLICT DO NOTHING",
                            *ids,
                            item["exp_id"],
                        )
            if task.current_step < current.current_step:
                raise CheckpointConflict("Cannot roll back a checkpoint")
            values = task.model_dump(
                mode="json",
                exclude={"task_exec_id", "run_id", "task_id", "max_steps", "created_at"},
            )
            values["updated_at"] = utc_now().isoformat()
            fields = ",".join(f"{name}=?" for name in values)
            updated = await tx.one(
                f"UPDATE tasks SET {fields} WHERE run_id=? AND task_id=? AND lease_epoch=? RETURNING *",
                *values.values(),
                *ids,
                epoch or 0,
            )
            self._fence(updated, epoch)
            if run is not None:
                await self._finish(tx, run)
            return self._row_to_task(updated)

    async def _finish(self, tx: Transaction, run: RunRecord) -> RunRecord:
        expected = run.config_json.get("task_ids")
        if not isinstance(expected, list) or not expected or run.status == "completed":
            return run
        rows = await (
            await tx.execute("SELECT * FROM tasks WHERE run_id=? ORDER BY task_id", run.run_id)
        ).fetchall()
        if len(rows) != len(expected) or {t["task_id"] for t in rows} != set(expected):
            return run
        if any(t["status"] not in _TERMINAL or t["final_passed"] is None for t in rows):
            return run
        summary = build_summary(run, [self._row_to_task(t) for t in rows])
        metrics = summary.model_dump(exclude={"run", "tasks"})
        updated = await tx.one(
            "UPDATE runs SET status='completed',metrics_json=?,updated_at=? WHERE run_id=? RETURNING *",
            json.dumps(metrics),
            utc_now().isoformat(),
            run.run_id,
        )
        return self._row_to_run(updated)

    async def finalize_run_if_ready(
        self, run_id: str, *, task_id: str | None = None, epoch: int | None = None
    ) -> RunRecord:
        async with self._transaction() as tx:
            run = await self._lock_run(tx, run_id)
            if epoch is not None:
                row = await tx.one(_TASK + tx.lock, run_id, task_id)
                self._fence(row, epoch)
                if row["status"] not in _TERMINAL:
                    raise CheckpointConflict("Cannot acknowledge an unfinished task")
            return await self._finish(tx, run)

    async def upsert_task(self, task: TaskRecord) -> None:
        await self.commit_checkpoint(task)

    async def record_step(self, trace: StepTrace) -> None:
        async with self._transaction() as tx:
            row = await tx.one(_TASK + tx.lock, trace.run_id, trace.task_id)
            if row is not None:
                self._fence(row, None)
            await self._insert_step(tx, trace)
