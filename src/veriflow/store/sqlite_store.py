"""Async SQLite WAL StateStore implementing full Checkpoint & Idempotency semantics.

Mirrors `sql/schema.sql` so local dev/CI tests exercise identical state transitions,
step-level checkpoints, UNIQUE idempotency_key constraints, and composite indexes.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

import aiosqlite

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

SQLITE_DDL = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    mode TEXT NOT NULL,
    dataset_split TEXT NOT NULL DEFAULT 'smoke',
    model_name TEXT NOT NULL,
    rsi_version TEXT NOT NULL DEFAULT 'v0',
    status TEXT NOT NULL DEFAULT 'running',
    config_json TEXT NOT NULL DEFAULT '{}',
    metrics_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tasks (
    task_exec_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    task_id TEXT NOT NULL,
    status TEXT NOT NULL,
    current_step INTEGER NOT NULL DEFAULT 0,
    max_steps INTEGER NOT NULL DEFAULT 4,
    final_passed INTEGER,
    failure_category TEXT NOT NULL DEFAULT 'NONE',
    final_code TEXT NOT NULL DEFAULT '',
    total_prompt_tokens INTEGER NOT NULL DEFAULT 0,
    total_completion_tokens INTEGER NOT NULL DEFAULT 0,
    total_cost_usd REAL NOT NULL DEFAULT 0.0,
    total_latency_ms REAL NOT NULL DEFAULT 0.0,
    circuit_reason TEXT,
    worker_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(run_id, task_id)
);

CREATE TABLE IF NOT EXISTS step_traces (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    task_id TEXT NOT NULL,
    step_idx INTEGER NOT NULL,
    phase TEXT NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE,
    code_snapshot TEXT NOT NULL,
    code_diff TEXT NOT NULL DEFAULT '',
    exit_code INTEGER NOT NULL DEFAULT 0,
    passed INTEGER NOT NULL DEFAULT 0,
    error_category TEXT NOT NULL DEFAULT 'NONE',
    error_signature TEXT NOT NULL DEFAULT '',
    stderr_raw TEXT NOT NULL DEFAULT '',
    stderr_compact TEXT NOT NULL DEFAULT '',
    raw_stderr_chars INTEGER NOT NULL DEFAULT 0,
    compact_stderr_chars INTEGER NOT NULL DEFAULT 0,
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    llm_ms REAL NOT NULL DEFAULT 0.0,
    sandbox_ms REAL NOT NULL DEFAULT 0.0,
    ttft_ms REAL NOT NULL DEFAULT 0.0,
    model_used TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    UNIQUE(run_id, task_id, step_idx, phase)
);

CREATE TABLE IF NOT EXISTS experiences (
    exp_id TEXT PRIMARY KEY,
    version_tag TEXT NOT NULL DEFAULT 'candidate',
    pattern_type TEXT NOT NULL,
    lib_tags_json TEXT NOT NULL DEFAULT '[]',
    error_category TEXT NOT NULL DEFAULT 'NONE',
    rule_text TEXT NOT NULL,
    source_task_id TEXT NOT NULL DEFAULT '',
    embedding_json TEXT,
    inject_count INTEGER NOT NULL DEFAULT 0,
    pass_after_inject INTEGER NOT NULL DEFAULT 0,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS gate_audits (
    audit_id TEXT PRIMARY KEY,
    candidate_version TEXT NOT NULL,
    baseline_version TEXT NOT NULL,
    anchor_total INTEGER NOT NULL,
    newly_passed INTEGER NOT NULL,
    regressed INTEGER NOT NULL,
    net_gain INTEGER NOT NULL,
    approved INTEGER NOT NULL,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tasks_run_status_fail
    ON tasks (run_id, status, failure_category);
CREATE INDEX IF NOT EXISTS idx_traces_run_err_created
    ON step_traces (run_id, error_category, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_traces_task_step
    ON step_traces (run_id, task_id, step_idx);
CREATE INDEX IF NOT EXISTS idx_experiences_active_ver
    ON experiences (active, version_tag);
"""


class SQLiteStateStore:
    backend_name = "sqlite_wal"

    def __init__(self, db_path: Path | str):
        self._db_path = Path(db_path)
        self._conn: aiosqlite.Connection | None = None

    async def init(self) -> None:
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(str(self._db_path))
        self._conn.row_factory = aiosqlite.Row
        await self._conn.executescript(SQLITE_DDL)
        await self._conn.commit()

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    def _require_conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("SQLiteStateStore not initialized; call await store.init() first.")
        return self._conn

    async def create_run(self, run: RunRecord) -> None:
        conn = self._require_conn()
        await conn.execute(
            """
            INSERT INTO runs (
                run_id, mode, dataset_split, model_name, rsi_version, status,
                config_json, metrics_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run.run_id,
                run.mode.value,
                run.dataset_split.value,
                run.model_name,
                run.rsi_version,
                run.status,
                json.dumps(run.config_json, ensure_ascii=False),
                json.dumps(run.metrics_json, ensure_ascii=False),
                run.created_at.isoformat(),
                run.updated_at.isoformat(),
            ),
        )
        await conn.commit()

    async def update_run(
        self, run_id: str, *, status: str, metrics_json: dict[str, Any]
    ) -> None:
        conn = self._require_conn()
        await conn.execute(
            "UPDATE runs SET status = ?, metrics_json = ?, updated_at = ? WHERE run_id = ?",
            (status, json.dumps(metrics_json, ensure_ascii=False), utc_now().isoformat(), run_id),
        )
        await conn.commit()

    def _row_to_run(self, row: aiosqlite.Row) -> RunRecord:
        return RunRecord(
            run_id=row["run_id"],
            mode=RunMode(row["mode"]),
            dataset_split=DatasetSplit(row["dataset_split"]),
            model_name=row["model_name"],
            rsi_version=row["rsi_version"],
            status=row["status"],
            config_json=json.loads(row["config_json"]),
            metrics_json=json.loads(row["metrics_json"]),
            created_at=datetime.fromisoformat(row["created_at"]),
            updated_at=datetime.fromisoformat(row["updated_at"]),
        )

    async def get_run(self, run_id: str) -> RunRecord | None:
        conn = self._require_conn()
        cur = await conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,))
        row = await cur.fetchone()
        return self._row_to_run(row) if row else None

    async def list_runs(self, limit: int = 20) -> list[RunRecord]:
        conn = self._require_conn()
        cur = await conn.execute(
            "SELECT * FROM runs ORDER BY created_at DESC LIMIT ?", (limit,)
        )
        rows = await cur.fetchall()
        return [self._row_to_run(r) for r in rows]

    async def upsert_task(self, task: TaskRecord) -> None:
        conn = self._require_conn()
        now_iso = utc_now().isoformat()
        await conn.execute(
            """
            INSERT INTO tasks (
                task_exec_id, run_id, task_id, status, current_step, max_steps,
                final_passed, failure_category, final_code,
                total_prompt_tokens, total_completion_tokens, total_cost_usd,
                total_latency_ms, circuit_reason, worker_id, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(task_exec_id) DO UPDATE SET
                status = excluded.status,
                current_step = excluded.current_step,
                final_passed = excluded.final_passed,
                failure_category = excluded.failure_category,
                final_code = excluded.final_code,
                total_prompt_tokens = excluded.total_prompt_tokens,
                total_completion_tokens = excluded.total_completion_tokens,
                total_cost_usd = excluded.total_cost_usd,
                total_latency_ms = excluded.total_latency_ms,
                circuit_reason = excluded.circuit_reason,
                worker_id = excluded.worker_id,
                updated_at = excluded.updated_at
            """,
            (
                task.task_exec_id,
                task.run_id,
                task.task_id,
                task.status.value,
                task.current_step,
                task.max_steps,
                None if task.final_passed is None else int(task.final_passed),
                task.failure_category.value,
                task.final_code,
                task.total_prompt_tokens,
                task.total_completion_tokens,
                task.total_cost_usd,
                task.total_latency_ms,
                task.circuit_reason,
                task.worker_id,
                task.created_at.isoformat(),
                now_iso,
            ),
        )
        await conn.commit()

    def _row_to_task(self, row: aiosqlite.Row) -> TaskRecord:
        return TaskRecord(
            task_exec_id=row["task_exec_id"],
            run_id=row["run_id"],
            task_id=row["task_id"],
            status=TaskStatus(row["status"]),
            current_step=row["current_step"],
            max_steps=row["max_steps"],
            final_passed=None if row["final_passed"] is None else bool(row["final_passed"]),
            failure_category=FailureCategory(row["failure_category"]),
            final_code=row["final_code"],
            total_prompt_tokens=row["total_prompt_tokens"],
            total_completion_tokens=row["total_completion_tokens"],
            total_cost_usd=row["total_cost_usd"],
            total_latency_ms=row["total_latency_ms"],
            circuit_reason=row["circuit_reason"],
            worker_id=row["worker_id"],
            created_at=datetime.fromisoformat(row["created_at"]),
            updated_at=datetime.fromisoformat(row["updated_at"]),
        )

    async def get_task(self, run_id: str, task_id: str) -> TaskRecord | None:
        conn = self._require_conn()
        cur = await conn.execute(
            "SELECT * FROM tasks WHERE run_id = ? AND task_id = ?", (run_id, task_id)
        )
        row = await cur.fetchone()
        return self._row_to_task(row) if row else None

    async def list_tasks(self, run_id: str) -> list[TaskRecord]:
        conn = self._require_conn()
        cur = await conn.execute(
            "SELECT * FROM tasks WHERE run_id = ? ORDER BY task_id ASC", (run_id,)
        )
        rows = await cur.fetchall()
        return [self._row_to_task(r) for r in rows]

    def _row_to_step(self, row: aiosqlite.Row) -> StepTrace:
        return StepTrace(
            run_id=row["run_id"],
            task_id=row["task_id"],
            step_idx=row["step_idx"],
            phase=StepPhase(row["phase"]),
            idempotency_key=row["idempotency_key"],
            code_snapshot=row["code_snapshot"],
            code_diff=row["code_diff"],
            exit_code=row["exit_code"],
            passed=bool(row["passed"]),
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
            created_at=datetime.fromisoformat(row["created_at"]),
        )

    async def get_step_by_idempotency_key(self, idempotency_key: str) -> StepTrace | None:
        conn = self._require_conn()
        cur = await conn.execute(
            "SELECT * FROM step_traces WHERE idempotency_key = ?", (idempotency_key,)
        )
        row = await cur.fetchone()
        return self._row_to_step(row) if row else None

    async def has_step(self, run_id: str, task_id: str, step_idx: int, phase: StepPhase) -> bool:
        conn = self._require_conn()
        cur = await conn.execute(
            "SELECT 1 FROM step_traces WHERE run_id = ? AND task_id = ? AND step_idx = ? AND phase = ?",
            (run_id, task_id, step_idx, phase.value),
        )
        return (await cur.fetchone()) is not None

    async def record_step(self, trace: StepTrace) -> None:
        conn = self._require_conn()
        await conn.execute(
            """
            INSERT OR IGNORE INTO step_traces (
                run_id, task_id, step_idx, phase, idempotency_key,
                code_snapshot, code_diff, exit_code, passed,
                error_category, error_signature, stderr_raw, stderr_compact,
                raw_stderr_chars, compact_stderr_chars,
                prompt_tokens, completion_tokens, llm_ms, sandbox_ms, ttft_ms,
                model_used, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                int(trace.passed),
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
                trace.created_at.isoformat(),
            ),
        )
        await conn.commit()

    async def list_steps(self, run_id: str, task_id: str | None = None) -> list[StepTrace]:
        conn = self._require_conn()
        if task_id is None:
            cur = await conn.execute(
                "SELECT * FROM step_traces WHERE run_id = ? ORDER BY task_id ASC, step_idx ASC, id ASC",
                (run_id,),
            )
        else:
            cur = await conn.execute(
                "SELECT * FROM step_traces WHERE run_id = ? AND task_id = ? ORDER BY step_idx ASC, id ASC",
                (run_id, task_id),
            )
        rows = await cur.fetchall()
        return [self._row_to_step(r) for r in rows]

    async def save_experience(self, rule: ExperienceRule) -> None:
        conn = self._require_conn()
        await conn.execute(
            """
            INSERT INTO experiences (
                exp_id, version_tag, pattern_type, lib_tags_json, error_category,
                rule_text, source_task_id, embedding_json, inject_count,
                pass_after_inject, active, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(exp_id) DO UPDATE SET
                version_tag = excluded.version_tag,
                rule_text = excluded.rule_text,
                embedding_json = excluded.embedding_json,
                active = excluded.active
            """,
            (
                rule.exp_id,
                rule.version_tag,
                rule.pattern_type.value,
                json.dumps(rule.lib_tags),
                rule.error_category.value,
                rule.rule_text,
                rule.source_task_id,
                json.dumps(rule.embedding) if rule.embedding is not None else None,
                rule.inject_count,
                rule.pass_after_inject,
                int(rule.active),
                rule.created_at.isoformat(),
            ),
        )
        await conn.commit()

    async def list_experiences(
        self, *, active_only: bool = True, version_tag: str | None = None
    ) -> list[ExperienceRule]:
        conn = self._require_conn()
        clauses: list[str] = []
        params: list[Any] = []
        if active_only:
            clauses.append("active = 1")
        if version_tag is not None:
            clauses.append("version_tag = ?")
            params.append(version_tag)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        cur = await conn.execute(
            f"SELECT * FROM experiences {where} ORDER BY created_at DESC", params
        )
        rows = await cur.fetchall()
        return [
            ExperienceRule(
                exp_id=r["exp_id"],
                version_tag=r["version_tag"],
                pattern_type=PatternType(r["pattern_type"]),
                lib_tags=json.loads(r["lib_tags_json"]),
                error_category=FailureCategory(r["error_category"]),
                rule_text=r["rule_text"],
                source_task_id=r["source_task_id"],
                embedding=json.loads(r["embedding_json"]) if r["embedding_json"] else None,
                inject_count=r["inject_count"],
                pass_after_inject=r["pass_after_inject"],
                active=bool(r["active"]),
                created_at=datetime.fromisoformat(r["created_at"]),
            )
            for r in rows
        ]

    async def update_experience_utility(self, exp_id: str, *, passed: bool) -> None:
        conn = self._require_conn()
        await conn.execute(
            """
            UPDATE experiences
            SET inject_count = inject_count + 1,
                pass_after_inject = pass_after_inject + ?
            WHERE exp_id = ?
            """,
            (1 if passed else 0, exp_id),
        )
        await conn.commit()

    async def promote_experiences(self, candidate_version: str, target_version: str) -> int:
        conn = self._require_conn()
        cur = await conn.execute(
            "UPDATE experiences SET version_tag = ? WHERE version_tag = ? AND active = 1",
            (target_version, candidate_version),
        )
        await conn.commit()
        return cur.rowcount

    async def record_gate_audit(self, verdict: GateVerdict) -> None:
        conn = self._require_conn()
        await conn.execute(
            """
            INSERT INTO gate_audits (
                audit_id, candidate_version, baseline_version, anchor_total,
                newly_passed, regressed, net_gain, approved, reason, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                verdict.audit_id,
                verdict.candidate_version,
                verdict.baseline_version,
                verdict.anchor_total,
                verdict.newly_passed,
                verdict.regressed,
                verdict.net_gain,
                int(verdict.approved),
                verdict.reason,
                verdict.created_at.isoformat(),
            ),
        )
        await conn.commit()
