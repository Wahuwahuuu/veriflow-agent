"""Strongly-typed Pydantic v2 domain models and state machine contracts."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field


def utc_now() -> datetime:
    return datetime.now(UTC)


class RunMode(StrEnum):
    ZERO_SHOT = "zero_shot"
    HARNESS = "harness"
    NAIVE_MEMORY = "naive_memory"
    GATED_RSI = "gated_rsi"


class DatasetSplit(StrEnum):
    SMOKE = "smoke"
    EVOLUTION = "evolution"
    HELD_OUT = "held_out"


class TaskStatus(StrEnum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    VERIFYING = "VERIFYING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    CIRCUIT_OPEN = "CIRCUIT_OPEN"


class StepPhase(StrEnum):
    GENERATE = "generate"
    SELF_TEST = "self_test"
    REPAIR = "repair"
    BLIND_VERIFY = "blind_verify"


class FailureCategory(StrEnum):
    NONE = "NONE"
    SYNTAX = "SYNTAX"
    IMPORT = "IMPORT"
    TYPE_OR_VALUE = "TYPE_OR_VALUE"
    ASSERTION = "ASSERTION"
    RUNTIME = "RUNTIME"
    TIMEOUT = "TIMEOUT"
    MEMORY_LIMIT = "MEMORY_LIMIT"
    CIRCUIT_OPEN = "CIRCUIT_OPEN"
    SANDBOX_ERROR = "SANDBOX_ERROR"


class PatternType(StrEnum):
    POSITIVE = "positive"
    ANTI_PATTERN = "anti_pattern"


class BenchmarkTask(BaseModel):
    """A single coding benchmark task.

    ANTI-LEAKAGE INVARIANT:
    `hidden_test` MUST NEVER be exposed to the online agent prompt or repair loop.
    It may only be executed inside `BLIND_VERIFY` (or offline distillation on `EVOLUTION` split).
    """

    task_id: str
    instruct_prompt: str
    hidden_test: str
    libs: list[str] = Field(default_factory=list)
    canonical_solution: str = ""
    split: DatasetSplit = DatasetSplit.SMOKE
    entry_point: str = "task_func"


class SandboxResult(BaseModel):
    exit_code: int
    passed: bool
    stdout: str = ""
    stderr: str = ""
    duration_ms: float = 0.0
    timed_out: bool = False
    error_category: FailureCategory = FailureCategory.NONE
    container_id: str = ""
    backend: str = "local"


class LLMUsage(BaseModel):
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    estimated_cost_usd: float = 0.0


class LLMResponse(BaseModel):
    content: str
    model: str
    usage: LLMUsage = Field(default_factory=LLMUsage)
    latency_ms: float = 0.0
    ttft_ms: float = 0.0
    used_fallback: bool = False
    thinking_enabled: bool = False


class StepTrace(BaseModel):
    run_id: str
    task_id: str
    step_idx: int
    phase: StepPhase
    idempotency_key: str
    code_snapshot: str
    code_diff: str = ""
    exit_code: int = 0
    passed: bool = False
    error_category: FailureCategory = FailureCategory.NONE
    error_signature: str = ""
    stderr_raw: str = ""
    stderr_compact: str = ""
    raw_stderr_chars: int = 0
    compact_stderr_chars: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    llm_ms: float = 0.0
    sandbox_ms: float = 0.0
    ttft_ms: float = 0.0
    model_used: str = ""
    created_at: datetime = Field(default_factory=utc_now)


class TaskRecord(BaseModel):
    task_exec_id: str
    run_id: str
    task_id: str
    status: TaskStatus = TaskStatus.PENDING
    current_step: int = 0
    max_steps: int = 4
    final_passed: bool | None = None
    failure_category: FailureCategory = FailureCategory.NONE
    final_code: str = ""
    total_prompt_tokens: int = 0
    total_completion_tokens: int = 0
    total_cost_usd: float = 0.0
    total_latency_ms: float = 0.0
    circuit_reason: str | None = None
    worker_id: str | None = None
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


class RunRecord(BaseModel):
    run_id: str
    mode: RunMode
    dataset_split: DatasetSplit = DatasetSplit.SMOKE
    model_name: str
    rsi_version: str = "v0"
    status: str = "running"
    config_json: dict[str, Any] = Field(default_factory=dict)
    metrics_json: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


class ExperienceRule(BaseModel):
    """Distilled, generalizable strategy or anti-pattern stored in ReasoningBank."""

    exp_id: str
    version_tag: str = "candidate"
    pattern_type: PatternType = PatternType.ANTI_PATTERN
    lib_tags: list[str] = Field(default_factory=list)
    error_category: FailureCategory = FailureCategory.NONE
    rule_text: str = Field(..., max_length=320)
    source_task_id: str = ""
    embedding: list[float] | None = None
    inject_count: int = 0
    pass_after_inject: int = 0
    active: bool = True
    created_at: datetime = Field(default_factory=utc_now)

    @property
    def utility_score(self) -> float:
        if self.inject_count == 0:
            return 0.5
        return self.pass_after_inject / self.inject_count


class GateVerdict(BaseModel):
    """Regression Gate decision preventing 'left-foot-stepping-on-right-foot' regressions."""

    audit_id: str
    candidate_version: str
    baseline_version: str
    anchor_total: int
    newly_passed: int
    regressed: int
    net_gain: int
    approved: bool
    reason: str
    created_at: datetime = Field(default_factory=utc_now)


class CreateRunRequest(BaseModel):
    mode: RunMode = RunMode.HARNESS
    dataset_split: DatasetSplit = DatasetSplit.SMOKE
    task_ids: list[str] | None = None
    max_tasks: int = Field(default=3, ge=1, le=200)
    max_steps: int = Field(default=4, ge=1, le=12)
    rsi_version: str = "v0"
    execute_inline: bool = Field(
        default=True,
        description="If true, execute immediately in API background task; else enqueue for worker.",
    )


class RunSummaryResponse(BaseModel):
    run: RunRecord
    tasks: list[TaskRecord]
    pass_rate: float
    total_tokens: int
    total_cost_usd: float
    avg_latency_ms: float
    failure_breakdown: dict[str, int]
