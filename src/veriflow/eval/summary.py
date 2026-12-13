"""Run metrics shared by queued workers and inline batches."""

from collections import Counter

from veriflow.schemas import RunRecord, RunSummaryResponse, TaskRecord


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
