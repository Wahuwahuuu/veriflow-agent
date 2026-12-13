"""Synthetic freeze and read-only checks. Never select a real blind item."""

from copy import deepcopy
from unittest.mock import AsyncMock

import pytest

from tests.conftest import ScriptedLLMProvider
from tests.test_blind_boundary import EXPECTED, ONLINE, PRIVATE, synthetic
from tests.test_rsi_gate import setup_gate
from veriflow.eval.catalog import TaskCatalog, check_mode
from veriflow.eval.freeze import blind_fingerprint
from veriflow.rsi.gate import RegressionGate
from veriflow.runtime import build_runtime
from veriflow.schemas import DatasetSplit, ExperienceRule, RunMode, RunRecord
from veriflow.store.experiences import bank_digest


@pytest.mark.parametrize("mode", list(RunMode))
def test_no_real_access_path(mode, monkeypatch):
    monkeypatch.setattr(TaskCatalog, "_load", lambda *a: pytest.fail("catalog access"))
    with pytest.raises(ValueError, match="sealed"):
        TaskCatalog(cycle=True).select(DatasetSplit.HELD_OUT)
    with pytest.raises(ValueError, match="Unavailable"):
        check_mode(DatasetSplit.HELD_OUT, mode)


async def test_all_arms_are_frozen_and_read_only(local_settings):
    task = synthetic(DatasetSplit.HELD_OUT)
    llm = ScriptedLLMProvider(
        ["def task_func(): return 2"] + ["def task_func(): return 2", ONLINE] * 3
    )
    rt = build_runtime(local_settings, llm_override=llm)
    await rt.startup()
    try:
        db = rt.store
        await db.save_experience(
            ExperienceRule(
                exp_id="raw",
                version_tag="naive-v1",
                rule_text="Observe input types.",
                source_task_id="other",
            )
        )
        raw = await db.freeze_bank("naive-v1")
        kw = await setup_gate(db, "clean")
        config = dict(
            task_ids=[task.task_id],
            policy_sha256="a" * 64,
            max_steps=4,
            sealed=True,
            banks={"naive-v1": raw, "v1": kw["digest"]},
        )
        runs = [
            RunRecord(
                run_id=f"arm{i}",
                mode=mode,
                model_name=local_settings.openai_model,
                dataset_split=DatasetSplit.HELD_OUT,
                rsi_version=version,
                config_json=deepcopy(config),
            )
            for i, (mode, version) in enumerate(
                zip(RunMode, ("v0", "v0", "naive-v1", "v1"), strict=True)
            )
        ]
        with pytest.raises(ValueError, match="Absent"):
            await blind_fingerprint(db, runs)
        assert (await RegressionGate(db).evaluate_and_promote(**kw)).approved
        fingerprint = await blind_fingerprint(db, runs)
        before = bank_digest(await db.list_experiences())
        for patch in (
            {"rsi_version": "candidate"},
            {"model_name": "drift"},
            {"dataset_split": DatasetSplit.EVOLUTION},
            {"config_json": {**config, "task_ids": ["different"]}},
            {"config_json": {**config, "rsi_stage": "calibration"}},
        ):
            with pytest.raises(ValueError):
                await blind_fingerprint(db, [*runs[:3], runs[3].model_copy(update=patch)])
        with pytest.raises(ValueError):
            await blind_fingerprint(db, runs[:3])
        altered = deepcopy(runs)
        for run in altered:
            run.config_json["banks"]["v1"] = "b" * 64
        with pytest.raises(ValueError, match="Bank version"):
            await blind_fingerprint(db, altered)

        async def lookup(**kwargs):
            return await db.list_experiences(version_tag=kwargs["version_tag"])

        rt.retriever.retrieve = AsyncMock(side_effect=lookup)
        for run in runs:
            await db.create_run(run)
            result = await rt.eval_runner.execute_one(run_id=run.run_id, task=task)
            assert result.final_passed is False
            scores = await db.list_steps(run.run_id)
            assert not scores[-1].error_signature and not scores[-1].stderr_raw
            assert all(marker not in repr((scores, llm.calls)) for marker in (PRIVATE, EXPECTED))
            assert await db.retrieval_snapshot(run.run_id, task.task_id) is None
            with pytest.raises(ValueError):
                await db.apply_calibration(run.run_id)
            with pytest.raises(ValueError):
                await db.save_retrieval_snapshot(run.run_id, task.task_id, [])
        async with db._transaction() as tx:
            assert not await tx.one("SELECT * FROM experience_injections")
        assert [c.kwargs["version_tag"] for c in rt.retriever.retrieve.await_args_list] == [
            "naive-v1",
            "v1",
        ]
        assert len(llm.calls) == 7 and rt.catalog.verified_suites == 0
        assert [i for i, c in enumerate(llm.calls) if "<untrusted_memory>" in repr(c)] == [3, 5]
        assert before == bank_digest(await db.list_experiences())
        assert await blind_fingerprint(db, runs) == fingerprint
    finally:
        await rt.shutdown()
