"""Tests for ReasoningBank anti-leakage guard and strict 0-regression gate."""

from __future__ import annotations

import pytest

from tests.conftest import ScriptedLLMProvider
from veriflow.config import Settings
from veriflow.rsi.distiller import ExperienceDistiller
from veriflow.rsi.gate import RegressionGate
from veriflow.schemas import BenchmarkTask, DatasetSplit, ExperienceRule, PatternType
from veriflow.store.sqlite_store import SQLiteStateStore


@pytest.mark.asyncio
async def test_distiller_blocks_held_out_leakage(local_settings: Settings) -> None:
    store = SQLiteStateStore(local_settings.veriflow_sqlite_path)
    await store.init()
    try:
        distiller = ExperienceDistiller(
            settings=local_settings, store=store, llm=ScriptedLLMProvider(["Avoid NaN"])
        )
        held_out_task = BenchmarkTask(
            task_id="BCB/999",
            instruct_prompt="Compute stats",
            hidden_test="pass",
            split=DatasetSplit.HELD_OUT,
        )
        with pytest.raises(ValueError, match="Anti-leakage violation"):
            await distiller.distill_from_failure(task=held_out_task, traces=[])
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_regression_gate_rejects_dirty_memory_and_approves_clean_gain(
    local_settings: Settings,
) -> None:
    store = SQLiteStateStore(local_settings.veriflow_sqlite_path)
    await store.init()
    try:
        await store.save_experience(
            ExperienceRule(
                exp_id="exp-dirty",
                version_tag="cand-dirty",
                pattern_type=PatternType.ANTI_PATTERN,
                lib_tags=["pandas"],
                rule_text="Overfitted rule that breaks existing task.",
            )
        )
        await store.save_experience(
            ExperienceRule(
                exp_id="exp-clean",
                version_tag="cand-clean",
                pattern_type=PatternType.ANTI_PATTERN,
                lib_tags=["pandas"],
                rule_text="Reset index after filtering before positional indexing.",
            )
        )

        gate = RegressionGate(store)
        baseline = {"t1": True, "t2": False, "t3": False, "t4": True}

        # Dirty candidate fixes t2+t3 (+2) but breaks t1 (-1) -> MUST REJECT!
        dirty_verdict = await gate.evaluate_and_promote(
            baseline_pass_map=baseline,
            candidate_pass_map={"t1": False, "t2": True, "t3": True, "t4": True},
            baseline_version="v0",
            candidate_version="cand-dirty",
            target_version="v1",
        )
        assert dirty_verdict.approved is False
        assert dirty_verdict.regressed == 1
        assert len(await store.list_experiences(version_tag="v1")) == 0

        # Clean candidate fixes t2 (+1) with 0 regressions -> MUST APPROVE & PROMOTE!
        clean_verdict = await gate.evaluate_and_promote(
            baseline_pass_map=baseline,
            candidate_pass_map={"t1": True, "t2": True, "t3": False, "t4": True},
            baseline_version="v0",
            candidate_version="cand-clean",
            target_version="v1",
        )
        assert clean_verdict.approved is True
        assert clean_verdict.newly_passed == 1
        assert clean_verdict.regressed == 0
        promoted = await store.list_experiences(version_tag="v1")
        assert [e.exp_id for e in promoted] == ["exp-clean"]
    finally:
        await store.close()
