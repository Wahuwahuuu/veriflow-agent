"""The single execution boundary for private suites, including the reference gate."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from veriflow.eval.catalog import TaskCatalog

from veriflow.protocols import SandboxBackend
from veriflow.schemas import (
    BenchmarkTask,
    DatasetSplit,
    FailureCategory,
    RunRecord,
    StepPhase,
    StepTrace,
    TaskRecord,
)

# Never propagate an arbitrary exception name, message, traceback or signature hash.
_EXCEPTION_TYPES = frozenset(
    {
        "AssertionError",
        "AttributeError",
        "FileNotFoundError",
        "ImportError",
        "IndexError",
        "KeyError",
        "MemoryError",
        "ModuleNotFoundError",
        "NameError",
        "NotImplementedError",
        "OverflowError",
        "PermissionError",
        "RecursionError",
        "RuntimeError",
        "SyntaxError",
        "TimeoutError",
        "TypeError",
        "ValueError",
        "ZeroDivisionError",
    }
)


def safe_error_type(text: str) -> str:
    for line in reversed(text.splitlines()):
        name = line.partition(":")[0].strip()
        if name in _EXCEPTION_TYPES:
            return name
    return ""


@dataclass(frozen=True)
class BlindScore:
    passed: bool
    exit_code: int
    error_category: FailureCategory
    duration_ms: float


@dataclass(frozen=True)
class EvolutionScore(BlindScore):
    error_type: str


async def blind_verify(
    task: BenchmarkTask, code: str, sandbox: SandboxBackend, *, catalog: TaskCatalog | None = None
) -> BlindScore:
    """Return only scores for HELD_OUT, SMOKE and the unsplit reference gate."""
    suite = task.hidden_test
    if catalog is not None and task.task_id.startswith("BigCodeBench/"):
        from veriflow.eval.catalog import verified_bytes

        suite = verified_bytes(*catalog.suite_ref(task)).decode("utf-8")
    if not suite.strip():
        raise ValueError("Missing blind suite")
    try:
        result = await sandbox.execute(code, suite)
    except Exception:
        # Backend exceptions can embed input or diagnostics. Cancellation still propagates.
        return BlindScore(False, -1, FailureCategory.SANDBOX_ERROR, 0.0)
    fields = (result.passed, result.exit_code, result.error_category, result.duration_ms)
    if task.split == DatasetSplit.EVOLUTION and not result.passed:
        return EvolutionScore(*fields, error_type=safe_error_type(result.stderr))
    return BlindScore(*fields)


def public_trace(trace: StepTrace) -> StepTrace:
    """Project even pre-M1 blind records onto the public score-only view."""
    if trace.phase != StepPhase.BLIND_VERIFY:
        return trace
    return StepTrace(
        run_id=trace.run_id,
        task_id=trace.task_id,
        step_idx=trace.step_idx,
        phase=trace.phase,
        idempotency_key="",
        code_snapshot="",
        passed=trace.passed,
        exit_code=trace.exit_code,
        error_category=trace.error_category,
        sandbox_ms=trace.sandbox_ms,
        created_at=trace.created_at,
    )


def public_reason(task: TaskRecord) -> str | None:
    if not task.circuit_reason:
        return None
    label = task.circuit_reason.partition(":")[0]
    allowed = {
        "token_budget",
        "cost_budget",
        "invalid_self_test",
        "sandbox_error",
        "noop_code_diff_detected",
        "repeated_error_signature",
    }
    return label if label in allowed else "other"


def public_run(run: RunRecord) -> RunRecord:
    """Project schemaless legacy metadata instead of exposing raw JSON."""
    metrics: dict[str, object] = {
        k: v
        for k, v in run.metrics_json.items()
        if k in {"pass_rate", "total_tokens", "total_cost_usd", "avg_latency_ms"}
        and isinstance(v, (int, float))
    }
    breakdown = run.metrics_json.get("failure_breakdown")
    if isinstance(breakdown, dict):
        metrics["failure_breakdown"] = {
            k: v
            for k, v in breakdown.items()
            if k in {x.value for x in FailureCategory if x != FailureCategory.NONE}
            and isinstance(v, int)
        }
    cfg: dict[str, object] = {
        k: v
        for k, v in run.config_json.items()
        if k in {"max_steps", "task_count"} and isinstance(v, int)
    }
    if run.config_json.get("dispatch") in ("queue", "inline", "experiment"):
        cfg["dispatch"] = run.config_json["dispatch"]
    ids = run.config_json.get("task_ids")
    if isinstance(ids, list) and all(
        isinstance(t, str) and t.startswith(("smoke/", "BigCodeBench/")) for t in ids
    ):
        cfg["task_ids"] = ids
    return run.model_copy(update={"metrics_json": metrics, "config_json": cfg})
