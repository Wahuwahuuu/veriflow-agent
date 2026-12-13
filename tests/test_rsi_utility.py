"""Injection bookkeeping is checkpointed, unique per task, and split-scoped."""

import pytest

from tests.test_postgres_store import store  # noqa: F401
from veriflow.protocols import CheckpointConflict, LeaseLost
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


async def test_only_actual_injections_count_once_after_restarts(store):  # noqa: F811
    ids = [f"task{i}" for i in range(6)]
    rid = "cal"
    await store.create_run(
        RunRecord(
            run_id=rid,
            dataset_split=DatasetSplit.EVOLUTION,
            mode=RunMode.GATED_RSI,
            rsi_version="utility",
            model_name="fake",
            config_json={
                "task_ids": ids,
                "rsi_stage": "calibration",
                "m4_passed": dict.fromkeys(ids, True),
            },
        )
    )
    rule = ExperienceRule(
        exp_id="cal-rule",
        source_task_id="outside",
        version_tag="utility",
        rule_text="Check columns.",
    )
    await store.save_experience(rule)
    for i, tid in enumerate(ids):
        task = TaskRecord(
            task_exec_id=rid + tid, run_id=rid, task_id=tid, status=TaskStatus.RUNNING
        )
        first = await store.claim_task(task)
        epoch = await store.claim_task(task)
        with pytest.raises(LeaseLost):
            await store.save_retrieval_snapshot(rid, tid, [rule], epoch=first)
        await store.save_retrieval_snapshot(rid, tid, [rule], epoch=epoch)
        with pytest.raises(CheckpointConflict):
            await store.save_retrieval_snapshot(rid, tid, [], epoch=epoch)
        if i != 5:
            for step, phase in enumerate((StepPhase.GENERATE, StepPhase.REPAIR)):
                trace = StepTrace(
                    run_id=rid,
                    task_id=tid,
                    step_idx=step,
                    phase=phase,
                    code_snapshot="pass",
                    idempotency_key=f"{rid}-{tid}-{step}",
                )
                await store.commit_checkpoint(task, trace, epoch=epoch)
                await store.commit_checkpoint(task, trace, epoch=epoch)
        if i == 0:
            with pytest.raises(ValueError):
                await store.apply_calibration(rid)
        task.final_passed = i in (1, 5)
        task.status = TaskStatus.SUCCEEDED if task.final_passed else TaskStatus.FAILED
        await store.commit_checkpoint(task, epoch=epoch)
    assert (await store.list_experiences(version_tag="utility"))[0].inject_count == 0
    assert await store.apply_calibration(rid) == 5
    assert await store.apply_calibration(rid) == 0
    (saved,) = await store.list_experiences(active_only=False, version_tag="utility")
    assert saved.inject_count == 5 and saved.pass_after_inject == 1 and saved.utility_score == 0.2
    assert not saved.active
    assert not await store.list_experiences(version_tag="utility")


@pytest.mark.parametrize(
    ("split", "stage"),
    [
        (DatasetSplit.HELD_OUT, "calibration"),
        (DatasetSplit.SMOKE, "calibration"),
        (DatasetSplit.EVOLUTION, "gate"),
    ],
)
async def test_utility_guard(store, split, stage):  # noqa: F811
    rid = f"guard-{split.value}-{stage}"
    await store.create_run(
        RunRecord(
            run_id=rid,
            dataset_split=split,
            mode=RunMode.GATED_RSI,
            model_name="fake",
            status="completed",
            config_json={"task_ids": ["a"], "rsi_stage": stage},
        )
    )
    with pytest.raises(ValueError):
        await store.apply_calibration(rid)
    if split != DatasetSplit.EVOLUTION:
        with pytest.raises(ValueError):
            await store.save_retrieval_snapshot(rid, "a", [])


@pytest.mark.parametrize(("n", "hits", "active"), [(4, 0, True), (5, 1, False), (10, 3, True)])
async def test_retirement_boundary(store, n, hits, active):  # noqa: F811
    eid = f"use-{n}"
    await store.save_experience(
        ExperienceRule(
            exp_id=eid,
            version_tag=eid,
            rule_text="Validate dimensions.",
            inject_count=n - 1,
            pass_after_inject=hits,
        )
    )
    await store.update_experience_utility(eid, passed=False)
    (row,) = await store.list_experiences(version_tag=eid, active_only=False)
    assert row.active is active


@pytest.mark.parametrize(
    ("n", "hits", "before", "active"),
    [
        (4, 0, 4, True),
        (5, 1, 1, True),
        (5, 2, 3, False),
        (5, 0, 0, False),
        (5, 1, 0, True),
        (0, 0, 0, True),
    ],
)
async def test_subset_lift_and_idempotent_settlement(store, n, hits, before, active):  # noqa: F811
    from tests.test_postgres_store import task, trace

    rid = f"lift-{n}-{hits}-{before}"
    ids = [f"sample{i}" for i in range(n + 2)]
    # Both unexposed controls passed M4. Counting either would incorrectly penalize a tie.
    baseline = {tid: i < before or i >= n for i, tid in enumerate(ids)}
    run = RunRecord(
        run_id=rid,
        mode=RunMode.GATED_RSI,
        model_name="fake",
        dataset_split=DatasetSplit.EVOLUTION,
        rsi_version=rid,
        config_json={"task_ids": ids, "rsi_stage": "calibration", "m4_passed": baseline},
    )
    await store.create_run(run)
    rule = ExperienceRule(
        exp_id=rid, source_task_id="other", version_tag=rid, rule_text="Preserve column alignment."
    )
    await store.save_experience(rule)
    for i, tid in enumerate(ids):
        row = task(rid, tid)
        epoch = await store.claim_task(row)
        selected = [rule] if i < n else []
        await store.save_retrieval_snapshot(rid, tid, selected, epoch=epoch)
        assert await store.retrieval_snapshot(rid, tid) == selected
        await store.commit_checkpoint(row, trace(row), epoch=epoch)
        row.final_passed = i < hits
        row.status = TaskStatus.SUCCEEDED if row.final_passed else TaskStatus.FAILED
        await store.commit_checkpoint(row, epoch=epoch)
    assert await store.apply_calibration(rid) == n
    assert await store.apply_calibration(rid) == 0
    (saved,) = await store.list_experiences(version_tag=rid, active_only=False)
    assert (saved.inject_count, saved.pass_after_inject, saved.active) == (n, hits, active)


@pytest.mark.parametrize("values", [None, {}, {"a": 1}, {"a": False, "b": True}, {"b": False}])
def test_incomplete_or_malformed_baselines_do_not_fall_back(values):
    from veriflow.rsi.utility import checked_baseline

    with pytest.raises(ValueError, match="baseline"):
        checked_baseline({"task_ids": ["a"], "m4_passed": values})
