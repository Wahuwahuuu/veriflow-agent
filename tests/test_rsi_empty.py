"""A complete but empty calibration has no A/B scores and can never publish."""

import pytest
from scripts.close_empty_rsi import REASON, reject_retired

from tests.test_postgres_store import store  # noqa: F401
from veriflow.schemas import (
    DatasetSplit,
    ExperienceRule,
    RunMode,
    RunRecord,
    StepPhase,
    StepTrace,
    TaskRecord,
    TaskStatus,
)
from veriflow.store.checkpoints import Transaction
from veriflow.store.experiences import bank_digest


async def test_empty_rejection_is_atomic_idempotent_and_unmeasured(store, monkeypatch):  # noqa: F811
    tag = "empty-control"
    ids = [f"fixture{x}" for x in range(6)]
    rules = [
        ExperienceRule(
            exp_id=tag + tid, source_task_id=tid, version_tag=tag, rule_text="Preserve array types."
        )
        for tid in ids[:2]
    ]
    for rule in rules:
        await store.save_experience(rule)
    initial = bank_digest(await store.list_experiences(version_tag=tag))
    run = RunRecord(
        run_id=tag,
        dataset_split=DatasetSplit.EVOLUTION,
        mode=RunMode.GATED_RSI,
        model_name="fixture",
        rsi_version=tag,
        config_json=dict(
            bank_digest=initial,
            task_ids=ids,
            rsi_stage="calibration",
            policy_sha256="fixed",
            m4_passed=dict.fromkeys(ids, True),
        ),
    )
    await store.create_run(run)
    picks = {}
    scores = {tid: i == 0 for i, tid in enumerate(ids)}
    for tid, passed in scores.items():
        chosen = [r for r in rules if r.source_task_id != tid]
        await store.save_retrieval_snapshot(tag, tid, chosen)
        picks[tid] = [r.exp_id for r in chosen]
        task = TaskRecord(
            task_exec_id=tag + tid,
            run_id=tag,
            task_id=tid,
            final_passed=passed,
            status=TaskStatus.SUCCEEDED if passed else TaskStatus.FAILED,
        )
        await store.commit_checkpoint(
            task,
            StepTrace(
                run_id=tag,
                task_id=tid,
                phase=StepPhase.GENERATE,
                step_idx=0,
                idempotency_key=tag + tid,
                code_snapshot="pass",
            ),
        )
    args = (store, run, ["anchor"], scores, picks)
    with pytest.raises(RuntimeError, match="unsettled"):
        await reject_retired(*args)
    assert await store.apply_calibration(tag) == 10
    with pytest.raises(RuntimeError, match="scope"):
        await reject_retired(store, run, [ids[0]], scores, picks)
    with pytest.raises(RuntimeError, match="outcomes"):
        await reject_retired(store, run, ["anchor"], dict.fromkeys(ids, True), picks)
    execute = Transaction.execute

    async def interrupt(self, sql, *args):
        if sql.startswith("INSERT INTO experience_versions"):
            raise RuntimeError("simulated interruption")
        return await execute(self, sql, *args)

    with monkeypatch.context() as patch:
        patch.setattr(Transaction, "execute", interrupt)
        with pytest.raises(RuntimeError, match="simulated"):
            await reject_retired(*args)
    async with store._transaction() as tx:
        assert not await tx.one("SELECT 1 FROM gate_audits WHERE candidate_version=?", tag)
    installed = await reject_retired(*args)
    assert await reject_retired(*args) == installed
    decision, details = installed
    assert not decision.approved and decision.anchor_total == 0 and decision.reason == REASON
    assert not details["measured"] and details["aa_rate"] is details["bb_rate"] is None
    assert details["measured_net_gain"] is details["target"] is None
    assert len(details["retired"]) == 2 and details["executed_pairs"] == 0
    with pytest.raises(ValueError):
        await store.update_experience_utility(rules[0].exp_id, passed=True)
    with pytest.raises(ValueError, match="unavailable"):
        await store.hybrid_recall(
            query="sample", lib_tags=[], vector=None, version_tag=tag, exclude_source="external"
        )
