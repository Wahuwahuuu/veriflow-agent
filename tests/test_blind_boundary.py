"""Use synthetic canaries, never real benchmark diagnostics, for boundary tests."""

from __future__ import annotations

from dataclasses import asdict
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from tests.conftest import ScriptedLLMProvider
from veriflow.api.app import create_app
from veriflow.eval.blind_verify import blind_verify, safe_error_type
from veriflow.rsi.distiller import ExperienceDistiller
from veriflow.runtime import build_runtime
from veriflow.schemas import (
    BenchmarkTask,
    DatasetSplit,
    ExperienceRule,
    FailureCategory,
    RunMode,
    RunRecord,
    StepPhase,
    StepTrace,
)

PRIVATE = "test_private_canary"
EXPECTED = "sentinel_9293"
SUITE = f"""import unittest
class T(unittest.TestCase):
    def {PRIVATE}(self):
        self.assertEqual(task_func(), '{EXPECTED}')
"""
ONLINE = """import unittest
class S(unittest.TestCase):
    def test_online(self):
        self.assertEqual(task_func(), 2, 'self_test_signal')
"""


def synthetic(split: DatasetSplit) -> BenchmarkTask:
    return BenchmarkTask(
        task_id="example/1",
        split=split,
        instruct_prompt="Write task_func",
        hidden_test=SUITE,
        canonical_solution="reference_canary",
    )


@pytest.mark.parametrize("split", list(DatasetSplit))
async def test_online_repair_score_storage_and_distillation(local_settings, split):
    task = synthetic(split)
    llm = ScriptedLLMProvider(["def task_func(): return 1", ONLINE, "def task_func(): return 2"])
    rt = build_runtime(local_settings, llm_override=llm)
    await rt.startup()
    try:
        exp = ExperienceRule(exp_id="online", version_tag="naive-v1", rule_text="Check edge cases.")
        await rt.store.save_experience(exp)
        rt.retriever.retrieve = AsyncMock(return_value=[exp])
        summary = await rt.eval_runner.execute_batch(
            tasks=[task], mode=RunMode.NAIVE_MEMORY, dataset_split=split, run_id="example"
        )
        assert summary.pass_rate == 0 and len(llm.calls) == 3
        resumed = await rt.eval_runner.execute_one(run_id="example", task=task)
        assert resumed == summary.tasks[0] and len(llm.calls) == 3
        assert rt.retriever.retrieve.await_count == 1
        stored = (await rt.store.list_experiences())[0]
        assert stored.inject_count == 0  # Only the explicit calibration stage can update utility.
        traces = await rt.store.list_steps("example")
        assert any(t.phase == StepPhase.REPAIR for t in traces)
        blind = traces[-1]
        assert blind.phase == StepPhase.BLIND_VERIFY
        assert blind.error_category == FailureCategory.ASSERTION
        assert not blind.passed and blind.exit_code == 1 and blind.sandbox_ms > 0
        assert not (
            blind.code_snapshot or blind.stderr_raw or blind.stderr_compact or blind.code_diff
        )
        assert not (blind.raw_stderr_chars or blind.compact_stderr_chars)
        assert blind.error_signature == (
            "AssertionError" if split == DatasetSplit.EVOLUTION else ""
        )
        for canary in (PRIVATE, EXPECTED, "reference_canary"):
            assert canary not in repr((llm.calls, summary, traces))
        judge = ScriptedLLMProvider(["Validate the result type."])
        distiller = ExperienceDistiller(settings=local_settings, store=rt.store, llm=judge)
        if split == DatasetSplit.EVOLUTION:
            # Emulate a legacy record containing raw text and a message-bearing signature.
            blind.stderr_raw = blind.stderr_compact = SUITE
            blind.error_signature = f"AssertionError: {PRIVATE} {EXPECTED}"
            await distiller.distill_from_failure(task=task, traces=traces)
            prompt = repr(judge.calls)
            assert "self_test_signal" in prompt and "AssertionError" in prompt
            assert PRIVATE not in prompt and EXPECTED not in prompt
            for key in ("task_id", "run_id"):
                with pytest.raises(ValueError, match="provenance"):
                    await distiller.distill_from_failure(
                        task=task, traces=[*traces, blind.model_copy(update={key: "other"})]
                    )
        else:
            score = await blind_verify(task, "def task_func(): return 2", rt.sandbox)
            assert set(asdict(score)) == {"passed", "exit_code", "error_category", "duration_ms"}
            for supplied in (task, synthetic(DatasetSplit.EVOLUTION)):
                with pytest.raises(ValueError, match="Anti-leakage"):
                    await distiller.distill_from_failure(task=supplied, traces=traces)
            assert not judge.calls
    finally:
        await rt.shutdown()
    db = local_settings.veriflow_sqlite_path.read_bytes()
    assert PRIVATE.encode() not in db and EXPECTED.encode() not in db


async def test_reject_split_mismatch_before_prompt_or_retrieval(local_settings):
    llm = ScriptedLLMProvider([])
    rt = build_runtime(local_settings, llm_override=llm)
    await rt.startup()
    try:
        task = synthetic(DatasetSplit.HELD_OUT)
        await rt.store.create_run(
            RunRecord(
                run_id="x",
                mode=RunMode.ZERO_SHOT,
                model_name="fake",
                dataset_split=DatasetSplit.EVOLUTION,
            )
        )
        for split in (DatasetSplit.EVOLUTION, DatasetSplit.HELD_OUT):
            with pytest.raises(ValueError, match="split"):
                await rt.eval_runner.execute_batch(
                    tasks=[task], mode=RunMode.NAIVE_MEMORY, dataset_split=split, run_id="x"
                )
        with pytest.raises(ValueError, match="split"):
            await rt.harness.execute_task(run_id="x", task=task, mode=RunMode.ZERO_SHOT)
        assert not llm.calls
    finally:
        await rt.shutdown()


async def test_backend_exception_and_custom_exception_names_do_not_escape():
    sandbox = AsyncMock()
    sandbox.execute.side_effect = RuntimeError(SUITE)
    score = await blind_verify(synthetic(DatasetSplit.HELD_OUT), "pass", sandbox)
    assert score.error_category == FailureCategory.SANDBOX_ERROR and PRIVATE not in repr(score)
    assert safe_error_type(f"{PRIVATE}Error: {EXPECTED}") == ""
    assert safe_error_type(f"KeyError: {EXPECTED}\nFAILED (errors=1)") == "KeyError"


def test_legacy_blind_diagnostics_projected_out_of_api_and_ui(local_settings):
    rt = build_runtime(local_settings, llm_override=ScriptedLLMProvider([]))
    run = RunRecord(
        run_id="old", mode=RunMode.HARNESS, dataset_split=DatasetSplit.HELD_OUT, model_name="fake"
    )
    legacy = StepTrace(
        run_id=run.run_id,
        task_id="example/1",
        step_idx=1,
        phase=StepPhase.BLIND_VERIFY,
        idempotency_key="old-key",
        code_snapshot=SUITE,
        code_diff=SUITE,
        stderr_raw=SUITE,
        stderr_compact=SUITE,
        error_signature=PRIVATE,
        model_used=EXPECTED,
        sandbox_ms=9.0,
    )
    rt.store.get_run = AsyncMock(return_value=run)
    rt.store.list_steps = AsyncMock(return_value=[legacy])
    with TestClient(create_app(runtime=rt)) as client:
        for path in ("/api/v1/runs/old/traces", "/ui/runs/old"):
            resp = client.get(path)
            assert resp.status_code == 200
            assert PRIVATE not in resp.text and EXPECTED not in resp.text
        assert client.get("/api/v1/runs/old/traces").json()[0]["sandbox_ms"] == 9.0
        assert client.post("/api/v1/runs", json={"dataset_split": "held_out"}).status_code == 400
