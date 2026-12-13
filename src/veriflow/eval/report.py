"""Auditable, score-only experiment exports. No provider bodies, candidates or diagnostics."""

from __future__ import annotations

from typing import Any

from veriflow.context.selftest import check_self_test
from veriflow.eval.blind_verify import public_reason, public_trace
from veriflow.eval.summary import run_metrics
from veriflow.llm.budget import BatchBudget, estimate_cost_usd
from veriflow.protocols import StateStore
from veriflow.schemas import FailureCategory, RunMode, RunRecord, StepPhase, TaskStatus


def require(ok: bool, message: str) -> None:
    if not ok:
        raise RuntimeError(message)


async def audit_arm(store: StateStore, run: RunRecord, budget: BatchBudget) -> dict[str, Any]:
    """Reconcile every billable logical step before dispatch and again before export."""
    rid = run.run_id
    tasks = {t.task_id: t for t in await store.list_tasks(rid)}
    ids = run.config_json["task_ids"]
    require(tasks.keys() <= set(ids), "Unexpected task")
    charges = {c.key: c for c in budget.charges if c.key.startswith(rid + "/")}
    traces = []
    for raw in await store.list_steps(rid):
        require(raw.task_id in tasks, "Unmatched trace")
        if raw.phase == StepPhase.BLIND_VERIFY:
            require(
                not (
                    raw.stderr_raw
                    or raw.stderr_compact
                    or raw.code_snapshot
                    or raw.code_diff
                    or raw.raw_stderr_chars
                    or raw.compact_stderr_chars
                ),
                "Unsafe blind record",
            )
        s = public_trace(raw)
        traces.append(s)
        require(s.error_category != FailureCategory.SANDBOX_ERROR, "Sandbox infrastructure failure")
        if s.phase == StepPhase.SELF_TEST and s.step_idx == 0:
            checked = check_self_test(s.code_snapshot, "task_func")
            require(
                checked.code == s.code_snapshot
                and not checked.removed_defs
                and not checked.removed_imports,
                "Invalid suite isolation",
            )
        if s.phase in (StepPhase.GENERATE, StepPhase.REPAIR) or (
            s.phase == StepPhase.SELF_TEST and s.step_idx == 0
        ):
            c = charges.pop(f"{rid}/{s.task_id}/{s.step_idx}/{s.phase.value}", None)
            require(
                c is not None
                and c.model == s.model_used == run.model_name
                and not c.fallback
                and not c.thinking
                and c.prompt_tokens == s.prompt_tokens > 0
                and c.completion_tokens == s.completion_tokens
                and c.estimated_cost_usd
                == estimate_cost_usd(s.model_used, s.prompt_tokens, s.completion_tokens),
                "Missing or inconsistent provider settlement",
            )
    require(not charges, "Settlement without a corresponding checkpoint")
    rows = []
    for tid in ids:
        if tid not in tasks:
            continue
        task = tasks[tid]
        steps = [s for s in traces if s.task_id == tid]
        scores = [s for s in steps if s.phase == StepPhase.BLIND_VERIFY]
        done = task.final_passed is not None
        require(
            len(scores) == int(done)
            and (
                not done
                or (
                    scores[0].passed == task.final_passed
                    and scores[0].error_category == task.failure_category
                    and task.status
                    == (TaskStatus.SUCCEEDED if task.final_passed else TaskStatus.FAILED)
                )
            ),
            "Inconsistent blind score",
        )
        calls = [s for s in steps if s.prompt_tokens]
        require(
            task.total_prompt_tokens == sum(s.prompt_tokens for s in calls)
            and task.total_completion_tokens == sum(s.completion_tokens for s in calls)
            and task.total_cost_usd
            == round(
                sum(
                    estimate_cost_usd(s.model_used, s.prompt_tokens, s.completion_tokens)
                    for s in calls
                ),
                6,
            ),
            "Inconsistent task accounting",
        )
        tests = [s for s in steps if s.phase == StepPhase.SELF_TEST and s.step_idx > 0]
        repairs = sum(s.phase == StepPhase.REPAIR for s in steps)
        if done:
            require(
                len(calls) == (1 if run.mode == RunMode.ZERO_SHOT else 2 + repairs),
                "Unexpected request count",
            )
        rows.append(
            {
                "task_id": tid,
                "passed": task.final_passed,
                "category": task.failure_category.value,
                "circuit": public_reason(task),
                "tests": len(tests),
                "repairs": repairs,
                "last_self_test_passed": tests[-1].passed if tests else None,
                "calls": len(calls),
                "prompt_tokens": task.total_prompt_tokens,
                "completion_tokens": task.total_completion_tokens,
                "estimated_usd": task.total_cost_usd,
                "latency_ms": task.total_latency_ms,
            }
        )
    return {
        "run_id": rid,
        "status": run.status,
        "metrics": run_metrics(list(tasks.values()), traces),
        "traces": len(traces),
        "tasks": rows,
    }


def compare(arms: dict[str, Any]) -> dict[str, list[str]]:
    """Only compare finished pairs. Keep the unpaired counts visible in the two arms."""
    controls, treatments = [
        {t["task_id"]: t["passed"] for t in arms[mode]["tasks"] if t["passed"] is not None}
        for mode in ("zero_shot", "harness")
    ]
    pairs: dict[str, list[str]] = {"gains": [], "regressions": [], "both_pass": [], "both_fail": []}
    for tid, x in controls.items():
        if tid not in treatments:
            continue
        y = treatments[tid]
        key = ("both_pass" if y else "regressions") if x else ("gains" if y else "both_fail")
        pairs[key].append(tid)
    return pairs


def markdown(report: dict[str, Any]) -> str:
    def fmt(n: float | None, spec: str = ".2f") -> str:
        return format(n, spec) if n is not None else "N/A"

    lines = [
        "# EVOLUTION paired baseline",
        "",
        f"Experiment `{report['run_id']}` · {report['calls']} calls · USD {report['estimated_usd']:.6f} estimated",
        "",
        "|Mode|Pass@1|Self-tests/task|Repairs/task|Calls|Input|Output|Est. USD|P95 ms|",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for mode, arm in report["arms"].items():
        m = arm["metrics"]
        lines.append(
            f"|{mode}|{m['passed']}/{m['completed']} ({fmt(m['pass_rate'], '.2%')})|"
            f"{fmt(m['avg_self_tests'])}|{fmt(m['avg_repairs'])}|{m['calls']}|{m['prompt_tokens']}|"
            f"{m['completion_tokens']}|{m['estimated_usd']:.6f}|{fmt(m['p95_latency_ms'])}|"
        )
    lines += ["", "## Paired changes", ""]
    for label, ids in report["pairs"].items():
        lines.append(f"- {label} ({len(ids)})  " + ", ".join(ids))
    for mode, arm in report["arms"].items():
        m = arm["metrics"]
        lines += [
            "",
            f"## {mode}",
            "",
            f"Failures `{m['failures']}` · Circuit stops `{m['circuits']}`",
            "",
            "|Subset|N|Raw|Compact|Saved|Wrapped|Saved|",
            "|---|---:|---:|---:|---:|---:|---:|",
        ]
        for key, c in m["compression"].items():
            lines.append(
                f"|{key}|{c['count']}|{c['raw_chars']}|{c['compact_chars']}|"
                f"{fmt(c['compact_saved_ratio'], '.2%')}|{c['wrapped_chars']}|{fmt(c['wrapped_saved_ratio'], '.2%')}|"
            )
    return "\n".join(lines) + "\n"
