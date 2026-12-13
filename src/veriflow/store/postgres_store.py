"""Production Async PostgreSQL StateStore backed by psycopg3 connection pool.

Activated when `VERIFLOW_MODE=production` or `VERIFLOW_STORE_BACKEND=postgres`
(after `docker compose up -d postgres`).
Milestone M3 validates integration tests and 100k-row `EXPLAIN ANALYZE` benchmarks.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from veriflow.schemas import (
    DatasetSplit,
    ExperienceRule,
    FailureCategory,
    GateVerdict,
    PatternType,
    RunMode,
    RunRecord,
    StepPhase,
    StepTrace,
    TaskRecord,
    TaskStatus,
    utc_now,
)


class PostgresStateStore:
    backend_name = "postgres"

    def __init__(self, database_url: str, *, schema_path: Path | None = None):
        self._dsn = database_url
        self._schema_path = schema_path
        self._pool: AsyncConnectionPool[Any] | None = None

    async def init(self) -> None:
        self._pool = AsyncConnectionPool(
            conninfo=self._dsn,
            min_size=2,
            max_size=10,
            open=False,
            kwargs={"row_factory": dict_row},
        )
        await self._pool.open()
        if self._schema_path and self._schema_path.exists():
            ddl = self._schema_path.read_text(encoding="utf-8")
            async with self._pool.connection() as conn:
                await conn.execute(ddl)
                await conn.commit()

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    def _require_pool(self) -> AsyncConnectionPool[Any]:
        if self._pool is None:
            raise RuntimeError("PostgresStateStore not initialized; call await store.init().")
        return self._pool

    async def create_run(self, run: RunRecord) -> None:
        async with self._require_pool().connection() as conn:
            await conn.execute(
                """
                INSERT INTO runs (
                    run_id, mode, dataset_split, model_name, rsi_version, status,
                    config_json, metrics_json, created_at, updated_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s, %s)
                """,
                (
                    run.run_id,
                    run.mode.value,
                    run.dataset_split.value,
                    run.model_name,
                    run.rsi_version,
                    run.status,
                    json.dumps(run.config_json),
                    json.dumps(run.metrics_json),
                    run.created_at,
                    run.updated_at,
                ),
            )
            await conn.commit()

    async def update_run(
        self, run_id: str, *, status: str, metrics_json: dict[str, Any]
    ) -> None:
        async with self._require_pool().connection() as conn:
            await conn.execute(
                """
                UPDATE runs
                SET status = %s, metrics_json = %s::jsonb, updated_at = %s
                WHERE run_id = %s
                """,
                (status, json.dumps(metrics_json), utc_now(), run_id),
            )
            await conn.commit()

    async def get_run(self, run_id: str) -> RunRecord | None:
        async with self._require_pool().connection() as conn:
            cur = await conn.execute("SELECT * FROM runs WHERE run_id = %s", (run_id,))
            row = await cur.fetchone()
            return self._row_to_run(row) if row else None

    async def list_runs(self, limit: int = 20) -> list[RunRecord]:
        async with self._require_pool().connection() as conn:
            cur = await conn.execute(
                "SELECT * FROM runs ORDER BY created_at DESC LIMIT %s", (limit,)
            )
            rows = await cur.fetchall()
            return [self._row_to_run(r) for r in rows]

    def _row_to_run(self, row: dict[str, Any]) -> RunRecord:
        return RunRecord(
            run_id=row["run_id"],
            mode=RunMode(row["mode"]),
            dataset_split=DatasetSplit(row["dataset_split"]),
            model_name=row["model_name"],
            rsi_version=row["rsi_version"],
            status=row["status"],
            config_json=row["config_json"] or {},
            metrics_json=row["metrics_json"] or {},
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    async def upsert_task(self, task: TaskRecord) -> None:
        async with self._require_pool().connection() as conn:
            await conn.execute(
                """
                INSERT INTO tasks (
                    task_exec_id, run_id, task_id, status, current_step, max_steps,
                    final_passed, failure_category, final_code,
                    total_prompt_tokens, total_completion_tokens, total_cost_usd,
                    total_latency_ms, circuit_reason, worker_id, created_at, updated_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (task_exec_id) DO UPDATE SET
                    status = EXCLUDED.status,
                    current_step = EXCLUDED.current_step,
                    final_passed = EXCLUDED.final_passed,
                    failure_category = EXCLUDED.failure_category,
                    final_code = EXCLUDED.final_code,
                    total_prompt_tokens = EXCLUDED.total_prompt_tokens,
                    total_completion_tokens = EXCLUDED.total_completion_tokens,
                    total_cost_usd = EXCLUDED.total_cost_usd,
                    total_latency_ms = EXCLUDED.total_latency_ms,
                    circuit_reason = EXCLUDED.circuit_reason,
                    worker_id = EXCLUDED.worker_id,
                    updated_at = NOW()
                """,
                (
                    task.task_exec_id,
                    task.run_id,
                    task.task_id,
                    task.status.value,
                    task.current_step,
                    task.max_steps,
                    task.final_passed,
                    task.failure_category.value,
                    task.final_code,
                    task.total_prompt_tokens,
                    task.total_completion_tokens,
                    task.total_cost_usd,
                    task.total_latency_ms,
                    task.circuit_reason,
                    task.worker_id,
                    task.created_at,
                    utc_now(),
                ),
            )
            await conn.commit()

    def _row_to_task(self, row: dict[str, Any]) -> TaskRecord:
        return TaskRecord(
            task_exec_id=row["task_exec_id"],
            run_id=row["run_id"],
            task_id=row["task_id"],
            status=TaskStatus(row["status"]),
            current_step=row["current_step"],
            max_steps=row["max_steps"],
            final_passed=row["final_passed"],
            failure_category=FailureCategory(row["failure_category"]),
            final_code=row["final_code"],
            total_prompt_tokens=row["total_prompt_tokens"],
            total_completion_tokens=row["total_completion_tokens"],
            total_cost_usd=row["total_cost_usd"],
            total_latency_ms=row["total_latency_ms"],
            circuit_reason=row["circuit_reason"],
            worker_id=row["worker_id"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    async def get_task(self, run_id: str, task_id: str) -> TaskRecord | None:
        async with self._require_pool().connection() as conn:
            cur = await conn.execute(
                "SELECT * FROM tasks WHERE run_id = %s AND task_id = %s", (run_id, task_id)
            )
            row = await cur.fetchone()
            return self._row_to_task(row) if row else None

    async def list_tasks(self, run_id: str) -> list[TaskRecord]:
        async with self._require_pool().connection() as conn:
            cur = await conn.execute(
                "SELECT * FROM tasks WHERE run_id = %s ORDER BY task_id ASC", (run_id,)
            )
            return [self._row_to_task(r) for r in await cur.fetchall()]

    def _row_to_step(self, row: dict[str, Any]) -> StepTrace:
        return StepTrace(
            run_id=row["run_id"],
            task_id=row["task_id"],
            step_idx=row["step_idx"],
            phase=StepPhase(row["phase"]),
            idempotency_key=row["idempotency_key"],
            code_snapshot=row["code_snapshot"],
            code_diff=row["code_diff"],
            exit_code=row["exit_code"],
            passed=row["passed"],
            error_category=FailureCategory(row["error_category"]),
            error_signature=row["error_signature"],
            stderr_raw=row["stderr_raw"],
            stderr_compact=row["stderr_compact"],
            raw_stderr_chars=row["raw_stderr_chars"],
            compact_stderr_chars=row["compact_stderr_chars"],
            prompt_tokens=row["prompt_tokens"],
            completion_tokens=row["completion_tokens"],
            llm_ms=row["llm_ms"],
            sandbox_ms=row["sandbox_ms"],
            ttft_ms=row["ttft_ms"],
            model_used=row["model_used"],
            created_at=row["created_at"],
        )

    async def get_step_by_idempotency_key(self, idempotency_key: str) -> StepTrace | None:
        async with self._require_pool().connection() as conn:
            cur = await conn.execute(
                "SELECT * FROM step_traces WHERE idempotency_key = %s", (idempotency_key,)
            )
            row = await cur.fetchone()
            return self._row_to_step(row) if row else None

    async def has_step(self, run_id: str, task_id: str, step_idx: int, phase: StepPhase) -> bool:
        async with self._require_pool().connection() as conn:
            cur = await conn.execute(
                """
                SELECT 1 FROM step_traces
                WHERE run_id = %s AND task_id = %s AND step_idx = %s AND phase = %s
                """,
                (run_id, task_id, step_idx, phase.value),
            )
            return (await cur.fetchone()) is not None

    async def record_step(self, trace: StepTrace) -> None:
        async with self._require_pool().connection() as conn:
            await conn.execute(
                """
                INSERT INTO step_traces (
                    run_id, task_id, step_idx, phase, idempotency_key,
                    code_snapshot, code_diff, exit_code, passed,
                    error_category, error_signature, stderr_raw, stderr_compact,
                    raw_stderr_chars, compact_stderr_chars,
                    prompt_tokens, completion_tokens, llm_ms, sandbox_ms, ttft_ms,
                    model_used, created_at
                ) VALUES (
                    %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
                ) ON CONFLICT (idempotency_key) DO NOTHING
                """,
                (
                    trace.run_id,
                    trace.task_id,
                    trace.step_idx,
                    trace.phase.value,
                    trace.idempotency_key,
                    trace.code_snapshot,
                    trace.code_diff,
                    trace.exit_code,
                    trace.passed,
                    trace.error_category.value,
                    trace.error_signature,
                    trace.stderr_raw,
                    trace.stderr_compact,
                    trace.raw_stderr_chars,
                    trace.compact_stderr_chars,
                    trace.prompt_tokens,
                    trace.completion_tokens,
                    trace.llm_ms,
                    trace.sandbox_ms,
                    trace.ttft_ms,
                    trace.model_used,
                    trace.created_at,
                ),
            )
            await conn.commit()

    async def list_steps(self, run_id: str, task_id: str | None = None) -> list[StepTrace]:
        async with self._require_pool().connection() as conn:
            if task_id is None:
                cur = await conn.execute(
                    """
                    SELECT * FROM step_traces
                    WHERE run_id = %s ORDER BY task_id ASC, step_idx ASC, id ASC
                    """,
                    (run_id,),
                )
            else:
                cur = await conn.execute(
                    """
                    SELECT * FROM step_traces
                    WHERE run_id = %s AND task_id = %s ORDER BY step_idx ASC, id ASC
                    """,
                    (run_id, task_id),
                )
            return [self._row_to_step(r) for r in await cur.fetchall()]

    async def save_experience(self, rule: ExperienceRule) -> None:
        vec_literal = (
            "[" + ",".join(f"{x:.6f}" for x in rule.embedding) + "]"
            if rule.embedding is not None
            else None
        )
        async with self._require_pool().connection() as conn:
            await conn.execute(
                """
                INSERT INTO experiences (
                    exp_id, version_tag, pattern_type, lib_tags, error_category,
                    rule_text, source_task_id, embedding, inject_count,
                    pass_after_inject, active, created_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s::vector, %s, %s, %s, %s)
                ON CONFLICT (exp_id) DO UPDATE SET
                    version_tag = EXCLUDED.version_tag,
                    rule_text = EXCLUDED.rule_text,
                    embedding = EXCLUDED.embedding,
                    active = EXCLUDED.active
                """,
                (
                    rule.exp_id,
                    rule.version_tag,
                    rule.pattern_type.value,
                    rule.lib_tags,
                    rule.error_category.value,
                    rule.rule_text,
                    rule.source_task_id,
                    vec_literal,
                    rule.inject_count,
                    rule.pass_after_inject,
                    rule.active,
                    rule.created_at,
                ),
            )
            await conn.commit()

    async def list_experiences(
        self, *, active_only: bool = True, version_tag: str | None = None
    ) -> list[ExperienceRule]:
        clauses: list[str] = []
        params: list[Any] = []
        if active_only:
            clauses.append("active = TRUE")
        if version_tag is not None:
            clauses.append("version_tag = %s")
            params.append(version_tag)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        async with self._require_pool().connection() as conn:
            cur = await conn.execute(
                f"SELECT exp_id, version_tag, pattern_type, lib_tags, error_category, "
                f"rule_text, source_task_id, inject_count, pass_after_inject, active, created_at "
                f"FROM experiences {where} ORDER BY created_at DESC",
                params,
            )
            rows = await cur.fetchall()
            return [
                ExperienceRule(
                    exp_id=r["exp_id"],
                    version_tag=r["version_tag"],
                    pattern_type=PatternType(r["pattern_type"]),
                    lib_tags=list(r["lib_tags"] or []),
                    error_category=FailureCategory(r["error_category"]),
                    rule_text=r["rule_text"],
                    source_task_id=r["source_task_id"],
                    inject_count=r["inject_count"],
                    pass_after_inject=r["pass_after_inject"],
                    active=r["active"],
                    created_at=r["created_at"],
                )
                for r in rows
            ]

    async def update_experience_utility(self, exp_id: str, *, passed: bool) -> None:
        async with self._require_pool().connection() as conn:
            await conn.execute(
                """
                UPDATE experiences
                SET inject_count = inject_count + 1,
                    pass_after_inject = pass_after_inject + %s
                WHERE exp_id = %s
                """,
                (1 if passed else 0, exp_id),
            )
            await conn.commit()

    async def promote_experiences(self, candidate_version: str, target_version: str) -> int:
        async with self._require_pool().connection() as conn:
            cur = await conn.execute(
                "UPDATE experiences SET version_tag = %s WHERE version_tag = %s AND active = TRUE",
                (target_version, candidate_version),
            )
            await conn.commit()
            return int(cur.rowcount or 0)

    async def record_gate_audit(self, verdict: GateVerdict) -> None:
        async with self._require_pool().connection() as conn:
            await conn.execute(
                """
                INSERT INTO gate_audits (
                    audit_id, candidate_version, baseline_version, anchor_total,
                    newly_passed, regressed, net_gain, approved, reason, created_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    verdict.audit_id,
                    verdict.candidate_version,
                    verdict.baseline_version,
                    verdict.anchor_total,
                    verdict.newly_passed,
                    verdict.regressed,
                    verdict.net_gain,
                    verdict.approved,
                    verdict.reason,
                    verdict.created_at,
                ),
            )
            await conn.commit()
