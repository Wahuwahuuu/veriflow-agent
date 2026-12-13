"""Tests for Harness state machine, self-test repair loop, and mid-run crash recovery."""

from __future__ import annotations

import pytest

from tests.conftest import ScriptedLLMProvider
from veriflow.config import Settings
from veriflow.eval.dataset import get_builtin_smoke_tasks
from veriflow.harness.engine import HarnessEngine
from veriflow.sandbox.local import LocalSubprocessSandbox
from veriflow.schemas import DatasetSplit, RunMode, RunRecord, StepPhase, TaskStatus
from veriflow.store.sqlite_store import SQLiteStateStore


@pytest.mark.asyncio
async def test_harness_repairs_bug_via_selftest_without_seeing_hidden_test(
    local_settings: Settings,
) -> None:
    task = get_builtin_smoke_tasks()[0]  # smoke/merge_intervals
    buggy_code = "```python\ndef task_func(intervals):\n    return intervals  # buggy\n```"
    self_test = (
        "```python\n"
        "import unittest\n"
        "class SelfTest(unittest.TestCase):\n"
        "    def test_merge(self):\n"
        "        self.assertEqual(task_func([(1, 3), (2, 5)]), [(1, 5)])\n"
        "```"
    )
    fixed_code = f"```python\n{task.canonical_solution}\n```"

    llm = ScriptedLLMProvider([buggy_code, self_test, fixed_code])
    store = SQLiteStateStore(local_settings.veriflow_sqlite_path)
    sandbox = LocalSubprocessSandbox(default_timeout_sec=5)
    await store.init()
    await sandbox.start()
    try:
        run_id = "run-repair-test"
        await store.create_run(
            RunRecord(
                run_id=run_id,
                mode=RunMode.HARNESS,
                dataset_split=DatasetSplit.SMOKE,
                model_name="fake",
            )
        )
        engine = HarnessEngine(settings=local_settings, store=store, sandbox=sandbox, llm=llm)
        rec = await engine.execute_task(run_id=run_id, task=task, mode=RunMode.HARNESS)

        assert rec.status == TaskStatus.SUCCEEDED
        assert rec.final_passed is True
        # Confirm hidden_test text never leaked into any LLM prompt
        for call in llm.calls:
            all_text = " ".join(m["content"] for m in call["messages"])  # type: ignore[index]
            assert "TestMergeIntervals" not in all_text
    finally:
        await sandbox.stop()
        await store.close()


@pytest.mark.asyncio
async def test_harness_recovers_losslessly_from_mid_run_crash(local_settings: Settings) -> None:
    task = get_builtin_smoke_tasks()[0]
    good_code = f"```python\n{task.canonical_solution}\n```"
    self_test = (
        "```python\n"
        "import unittest\n"
        "class SelfTest(unittest.TestCase):\n"
        "    def test_ok(self):\n"
        "        self.assertEqual(task_func([(1, 3), (3, 4)]), [(1, 4)])\n"
        "```"
    )

    store = SQLiteStateStore(local_settings.veriflow_sqlite_path)
    sandbox = LocalSubprocessSandbox(default_timeout_sec=5)
    await store.init()
    await sandbox.start()
    try:
        run_id = "run-chaos-resume"
        await store.create_run(
            RunRecord(
                run_id=run_id,
                mode=RunMode.HARNESS,
                dataset_split=DatasetSplit.SMOKE,
                model_name="fake",
            )
        )

        # Worker 1 crashes right after checkpointing Step 0
        llm_worker_1 = ScriptedLLMProvider([good_code])
        engine_1 = HarnessEngine(
            settings=local_settings, store=store, sandbox=sandbox, llm=llm_worker_1, worker_id="w1"
        )
        with pytest.raises(RuntimeError, match="CHAOS_INJECTED_CRASH_AFTER_STEP_0"):
            await engine_1.execute_task(
                run_id=run_id, task=task, mode=RunMode.HARNESS, crash_after_step=0
            )
        assert len(llm_worker_1.calls) == 1

        # Worker 2 resumes the same run_id + task_id: must NOT re-call Step 0 codegen!
        llm_worker_2 = ScriptedLLMProvider([self_test])
        engine_2 = HarnessEngine(
            settings=local_settings, store=store, sandbox=sandbox, llm=llm_worker_2, worker_id="w2"
        )
        resumed = await engine_2.execute_task(run_id=run_id, task=task, mode=RunMode.HARNESS)

        assert resumed.status == TaskStatus.SUCCEEDED
        assert resumed.final_passed is True
        # Only 1 LLM call (self-test generation), because Step 0 codegen was restored from checkpoint
        assert len(llm_worker_2.calls) == 1

        traces = await store.list_steps(run_id, task.task_id)
        gen_traces = [t for t in traces if t.phase == StepPhase.GENERATE]
        assert len(gen_traces) == 1
    finally:
        await sandbox.stop()
        await store.close()
