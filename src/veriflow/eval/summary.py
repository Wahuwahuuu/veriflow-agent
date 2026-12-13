"""Run metrics shared by queued workers and inline batches."""

import math
from collections import Counter
from typing import Any

from veriflow.context.sanitizer import wrap_untrusted_output
from veriflow.eval.blind_verify import public_reason, public_trace
from veriflow.schemas import (
    FailureCategory,
    RunRecord,
    RunSummaryResponse,
    StepPhase,
    StepTrace,
    TaskRecord,
)


def build_summary(run: RunRecord, tasks: list[TaskRecord]) -> RunSummaryResponse:
    total = len(tasks)
    passed = sum(1 for t in tasks if t.final_passed)
    pass_rate = round(passed / total, 4) if total else 0.0
    total_tokens = sum(t.total_prompt_tokens + t.total_completion_tokens for t in tasks)
    total_cost = round(sum(t.total_cost_usd for t in tasks), 6)
    avg_latency = round(sum(t.total_latency_ms for t in tasks) / total, 2) if total else 0.0
    breakdown = dict(Counter(t.failure_category.value for t in tasks))
    return RunSummaryResponse(
        run=run,
        tasks=tasks,
        pass_rate=pass_rate,
        total_tokens=total_tokens,
        total_cost_usd=total_cost,
        avg_latency_ms=avg_latency,
        failure_breakdown=breakdown,
    )


def _compression(failed: list[StepTrace]) -> dict[str, int | float | None]:
    raw = compact = wrapped = flagged = 0
    for trace in failed:
        text, suspected = wrap_untrusted_output(trace.stderr_compact, raw_text=trace.stderr_raw)
        raw += len(trace.stderr_raw)
        compact += len(trace.stderr_compact)
        wrapped += len(text)
        flagged += int(suspected)
    return {
        "count": len(failed),
        "raw_chars": raw,
        "compact_chars": compact,
        "wrapped_chars": wrapped,
        "compact_saved_ratio": (raw - compact) / raw if raw else None,
        "wrapped_saved_ratio": (raw - wrapped) / raw if raw else None,
        "injection_flags": flagged,
    }


def run_metrics(tasks: list[TaskRecord], traces: list[StepTrace]) -> dict[str, Any]:
    """Score completed tasks only. Resource totals include any paused work."""
    public = [public_trace(t) for t in traces]
    done = [t for t in tasks if t.final_passed is not None]
    latencies = sorted(t.total_latency_ms for t in done)
    ids = {t.task_id for t in done}
    executions = [s for s in public if s.phase == StepPhase.SELF_TEST and s.step_idx > 0]
    repairs = {(s.task_id, s.step_idx) for s in public if s.phase == StepPhase.REPAIR}
    failed = [s for s in executions if not s.passed]
    repaired = [s for s in failed if (s.task_id, s.step_idx) in repairs]
    passed = sum(bool(t.final_passed) for t in done)
    size = len(done)
    prompt = sum(t.total_prompt_tokens for t in tasks)
    completion = sum(t.total_completion_tokens for t in tasks)
    return {
        "completed": size,
        "passed": passed,
        "pass_rate": passed / size if size else None,
        "avg_self_tests": sum(s.task_id in ids for s in executions) / size if size else None,
        "avg_repairs": sum(tid in ids for tid, _ in repairs) / size if size else None,
        "self_tests": len(executions),
        "repairs": len(repairs),
        "calls": sum(s.prompt_tokens > 0 for s in public),
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion,
        "estimated_usd": round(sum(t.total_cost_usd for t in tasks), 6),
        "p95_latency_ms": latencies[math.ceil(0.95 * size) - 1] if size else None,
        "avg_latency_ms": round(sum(latencies) / size, 2) if size else None,
        "failures": dict(
            Counter(
                t.failure_category.value
                for t in done
                if not t.final_passed and t.failure_category != FailureCategory.NONE
            )
        ),
        "circuits": dict(Counter(reason for t in done if (reason := public_reason(t)))),
        "compression": {
            "all_failed": _compression(failed),
            "sent_to_repair": _compression(repaired),
        },
    }
