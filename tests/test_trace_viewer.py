"""Canaries for the trace projection, long public diffs and weighted diagnostics."""

from __future__ import annotations

from unittest.mock import AsyncMock

from fastapi.testclient import TestClient

from tests.conftest import ScriptedLLMProvider
from veriflow.api.app import create_app
from veriflow.api.templates import render_run_detail_html
from veriflow.eval.summary import run_metrics
from veriflow.runtime import build_runtime
from veriflow.schemas import (
    FailureCategory,
    RunMode,
    RunRecord,
    StepPhase,
    StepTrace,
    TaskRecord,
    TaskStatus,
)

PRIVATE = "private_848_trace_canary"


def trace(step, phase, code="", **kw):
    return StepTrace(
        run_id="demo",
        task_id="task",
        phase=phase,
        step_idx=step,
        idempotency_key=PRIVATE if phase == StepPhase.BLIND_VERIFY else "online",
        code_snapshot=code,
        **kw,
    )


def task():
    return TaskRecord(
        run_id="demo",
        task_id="task",
        task_exec_id="demo:task",
        status=TaskStatus.FAILED,
        total_latency_ms=900,
        final_passed=False,
        failure_category=FailureCategory.ASSERTION,
        circuit_reason="repeated_error_signature:" + PRIVATE,
        final_code=PRIVATE,
    )


def test_weighted_stats_use_failed_executions_and_actual_repair_pairs():
    failed = [
        trace(0, StepPhase.SELF_TEST, stderr_raw="ignored"),
        trace(1, StepPhase.SELF_TEST, stderr_raw="a" * 90, stderr_compact="a" * 45),
        trace(1, StepPhase.REPAIR),
        trace(2, StepPhase.SELF_TEST, stderr_raw="b" * 10, stderr_compact="b" * 30),
        trace(3, StepPhase.SELF_TEST, stderr_raw="pass", passed=True),
        trace(4, StepPhase.BLIND_VERIFY, stderr_raw=PRIVATE),
    ]
    m = run_metrics([task()], failed)
    assert m["avg_self_tests"] == 3 and m["avg_repairs"] == 1
    assert m["failures"] == {"ASSERTION": 1} and m["circuits"] == {"repeated_error_signature": 1}
    a, b = m["compression"]["all_failed"], m["compression"]["sent_to_repair"]
    assert (
        a["raw_chars"] == 100 and a["compact_saved_ratio"] == 0.25 and a["wrapped_saved_ratio"] < 0
    )
    assert b["raw_chars"] == 90 and b["compact_saved_ratio"] == 0.5 and b["count"] == 1
    assert run_metrics([], [failed[0]])["compression"]["all_failed"]["wrapped_saved_ratio"] is None
    many = [
        task().model_copy(update={"total_latency_ms": i, "final_passed": True})
        for i in range(1, 21)
    ]
    assert run_metrics(many, [])["p95_latency_ms"] == 19
    assert not run_metrics(many, [])["failures"]


def test_complete_side_by_side_diff_and_legacy_secrets(local_settings):
    run = RunRecord(
        run_id="demo",
        mode=RunMode.HARNESS,
        model_name="fake",
        metrics_json={"private": PRIVATE, "pass_rate": PRIVATE, "failure_breakdown": {PRIVATE: 1}},
        config_json={"tests": PRIVATE},
    )
    steps = [
        trace(0, StepPhase.GENERATE, "\n".join(f"old_{n}" for n in range(95))),
        trace(0, StepPhase.SELF_TEST, "public_generated_test"),
        trace(
            1,
            StepPhase.REPAIR,
            "\n".join(f"new_{n}" for n in range(95)) + "\n<script>bad()</script>",
            code_diff="TRUNCATED_DIFF",
        ),
        trace(
            2,
            StepPhase.BLIND_VERIFY,
            PRIVATE,
            stderr_compact=PRIVATE,
            stderr_raw=PRIVATE,
            error_signature=PRIVATE,
            code_diff=PRIVATE,
            model_used=PRIVATE,
            raw_stderr_chars=110,
        ),
    ]
    page = render_run_detail_html(run, [task()], steps)
    assert "N/A" in page and PRIVATE not in page and "TRUNCATED_DIFF" not in page
    assert "<script>" not in page and "&lt;script&gt;bad()&lt;/script&gt;" in page
    assert '<td class="del">old_94' in page and '<td class="ins">new_94' in page
    assert page.count("public_generated_test") == 1
    rt = build_runtime(local_settings, llm_override=ScriptedLLMProvider([]))
    rt.store.list_runs = AsyncMock(return_value=[run])
    rt.store.get_run = AsyncMock(return_value=run)
    rt.store.list_tasks = AsyncMock(return_value=[task()])
    rt.store.list_steps = AsyncMock(return_value=steps)
    with TestClient(create_app(runtime=rt)) as client:
        for path in (
            "/ui",
            "/ui/runs/demo",
            "/api/v1/runs",
            "/api/v1/runs/demo",
            "/api/v1/runs/demo/traces",
        ):
            response = client.get(path)
            assert response.status_code == 200 and PRIVATE not in response.text
