"""Tests for ReasoningBank anti-leakage guard and strict 0-regression gate."""

from __future__ import annotations

import json

import pytest

from tests.conftest import ScriptedLLMProvider
from tests.test_postgres_store import store  # noqa: F401
from veriflow.config import Settings
from veriflow.rsi.distiller import ExperienceDistiller
from veriflow.rsi.gate import RegressionGate, compare_pairs
from veriflow.schemas import (
    BenchmarkTask,
    DatasetSplit,
    ExperienceRule,
    RunMode,
    RunRecord,
    TaskRecord,
    TaskStatus,
)
from veriflow.store.checkpoints import Transaction
from veriflow.store.sqlite_store import SQLiteStateStore


@pytest.mark.asyncio
async def test_distiller_blocks_held_out_leakage(local_settings: Settings) -> None:
    local = SQLiteStateStore(local_settings.veriflow_sqlite_path)
    await local.init()
    try:
        distiller = ExperienceDistiller(
            settings=local_settings, store=local, llm=ScriptedLLMProvider(["Avoid NaN"])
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
        await local.close()


@pytest.mark.parametrize(
    "ids,rows",
    [
        ([], [{}] * 4),
        (["a", "b"], [{"a": True, "b": False}, {"b": True}] * 2),
        (["a"], [{"a": True}] * 3),
        (["a", "a"], [{"a": True}] * 4),
        (["a"], [{"a": False, "b": True}] * 4),
        (["a"], [{"a": None}] * 4),
        (["BigCodeBench/synthetic"], [{"BigCodeBench/synthetic": True}] * 4),
    ],
)
def test_incomplete_or_wrong_anchors(ids, rows):
    with pytest.raises(ValueError):
        compare_pairs(ids, rows)


def test_noise_and_distinct_gains():
    a = {"x": False, "y": False}
    first = {"x": True, "y": False}
    second = {"x": False, "y": True}
    unstable = compare_pairs(["x", "y"], [a, first, a, second])
    assert not unstable["approved"] and unstable["bb_rate"] == 1
    assert unstable["reasons"] == ["no_repeated_gain"]
    assert not compare_pairs(["x", "y"], [a, a, a, a])["approved"]
    assert compare_pairs(["x", "y"], [a, first, second, first])["aa_rate"] == 0.5


async def setup_gate(db, tag, dirty=False, split=DatasetSplit.EVOLUTION):
    keys = ["t1", "t2", "t3", "t4"]
    baseline = [True, False, False, True]
    ids = tuple(tag + suffix for suffix in ["a1", "b1", "a2", "b2"])
    await db.save_experience(
        ExperienceRule(
            exp_id=tag,
            version_tag=tag,
            source_task_id="other",
            rule_text="Reset the index before positional indexing.",
        )
    )
    digest = await db.freeze_bank(tag)
    for i, (rid, scores) in enumerate(
        zip(
            ids,
            [baseline, [not dirty, True, True, True], baseline, [True, True, False, True]],
            strict=True,
        )
    ):
        await db.create_run(
            RunRecord(
                run_id=rid,
                mode=RunMode.GATED_RSI if i % 2 else RunMode.HARNESS,
                dataset_split=split,
                model_name="fixed",
                rsi_version=tag if i % 2 else "v0",
                config_json=dict(
                    task_ids=keys,
                    round=1 + i // 2,
                    bank_digest=digest,
                    policy_sha256="same",
                    rsi_stage="gate",
                    reuse_retrieval=ids[1] if i == 3 else None,
                ),
            )
        )
        for tid, score in zip(keys, scores, strict=True):
            await db.upsert_task(
                TaskRecord(
                    run_id=rid,
                    task_id=tid,
                    task_exec_id=rid + tid,
                    final_passed=score,
                    status=TaskStatus.SUCCEEDED if score else TaskStatus.FAILED,
                )
            )
    return dict(
        candidate_version=tag,
        baseline_version="v0",
        target_version="v1",
        anchor_ids=keys,
        run_ids=ids,
        digest=digest,
    )


async def test_legacy_override_banned_and_split_verified(store):  # noqa: F811
    gate = RegressionGate(store)
    kw = await setup_gate(store, "invalid", split=DatasetSplit.SMOKE)
    with pytest.raises(ValueError, match="EVOLUTION"):
        await gate.evaluate_and_promote(**kw)
    with pytest.raises(ValueError):
        await gate.evaluate_and_promote(**kw, allow_zero_net_gain=True)
    with pytest.raises(ValueError):
        await gate.evaluate_and_promote(**kw, baseline_pass_map={}, candidate_pass_map={})


async def test_regression_gate_rejects_dirty_memory_and_approves_clean_gain(store, monkeypatch):  # noqa: F811
    gate = RegressionGate(store)
    dirty = await gate.evaluate_and_promote(**await setup_gate(store, "dirty", dirty=True))
    assert not dirty.approved and dirty.regressed == 1
    assert not await store.list_experiences(version_tag="v1")
    options = await setup_gate(store, "clean")
    original = Transaction.execute

    async def fail_after_audit(self, sql, *params):
        if sql.startswith("UPDATE experiences SET version_tag"):
            raise RuntimeError("publication interrupt")
        return await original(self, sql, *params)

    with monkeypatch.context() as patch:
        patch.setattr(Transaction, "execute", fail_after_audit)
        with pytest.raises(RuntimeError, match="publication interrupt"):
            await gate.evaluate_and_promote(**options)
    async with store._transaction() as tx:
        assert not await tx.one("SELECT * FROM gate_audits WHERE candidate_version='clean'")
        assert not await tx.one("SELECT * FROM experience_versions WHERE version_tag='v1'")
    with pytest.raises(ValueError):
        await gate.evaluate_and_promote(**(options | {"digest": "altered"}))
    approved = await gate.evaluate_and_promote(**options)
    assert approved.approved and approved.newly_passed == 1 and approved.regressed == 0
    assert [r.exp_id for r in await store.list_experiences(version_tag="v1")] == ["clean"]
    async with store._transaction() as tx:
        row = await tx.one("SELECT * FROM gate_audits WHERE audit_id=?", approved.audit_id)
        assert json.loads(row["details_json"])["repeated_gains"] == ["t2"]
    with pytest.raises(ValueError):
        await gate.evaluate_and_promote(**options)
    with pytest.raises(ValueError):
        await store.update_experience_utility("clean", passed=True)


async def test_recheck_audit_and_policy_inside_transaction(store, monkeypatch):  # noqa: F811
    gate = RegressionGate(store)
    opts = await setup_gate(store, "tamper")
    commit = store.commit_gate

    async def change_count(verdict, **kwargs):
        await commit(verdict.model_copy(update={"net_gain": 42}), **kwargs)

    monkeypatch.setattr(store, "commit_gate", change_count)
    with pytest.raises(ValueError, match="Inconsistent"):
        await gate.evaluate_and_promote(**opts)

    async def change_model(verdict, **kwargs):
        async with store._transaction() as tx:
            await tx.execute(
                "UPDATE runs SET model_name=? WHERE run_id=?", "different", opts["run_ids"][1]
            )
        await commit(verdict, **kwargs)

    monkeypatch.setattr(store, "commit_gate", change_model)
    with pytest.raises(ValueError, match="policy drift"):
        await gate.evaluate_and_promote(**opts)
    await store.verify_bank("tamper", opts["digest"])
    async with store._transaction() as tx:
        assert not await tx.one("SELECT * FROM gate_audits WHERE candidate_version='tamper'")
