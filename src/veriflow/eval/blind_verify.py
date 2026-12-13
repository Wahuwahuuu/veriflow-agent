"""The single execution boundary for private suites, including the reference gate."""

from __future__ import annotations

from dataclasses import dataclass

from veriflow.protocols import SandboxBackend
from veriflow.schemas import BenchmarkTask, DatasetSplit, FailureCategory, StepPhase, StepTrace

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


async def blind_verify(task: BenchmarkTask, code: str, sandbox: SandboxBackend) -> BlindScore:
    """Return only scores for HELD_OUT, SMOKE and the unsplit reference gate."""
    try:
        result = await sandbox.execute(code, task.hidden_test)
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
        idempotency_key=trace.idempotency_key,
        code_snapshot="",
        passed=trace.passed,
        exit_code=trace.exit_code,
        error_category=trace.error_category,
        sandbox_ms=trace.sandbox_ms,
        created_at=trace.created_at,
    )
