"""Close a fully retired M5-A bank without changing its frozen policy or running providers.

This command handles the empty-bank refusal after settlement. It cannot publish a
version, initiate an experiment, modify utility, or consume any API allowance.
"""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import json
import os
from typing import Any

from psycopg.conninfo import make_conninfo

from veriflow.eval.catalog import TaskCatalog
from veriflow.eval.report import audit_arm, require
from veriflow.llm.budget import BatchBudget
from veriflow.rsi.cycle import accounting
from veriflow.rsi.plan import CAL, ROOT, SCHEMA, Plan, dump
from veriflow.rsi.utility import checked_baseline, retire
from veriflow.schemas import DatasetSplit, GateVerdict, RunMode, RunRecord
from veriflow.store.compose import verify_compose
from veriflow.store.experiences import _audit, _lock_bank, _rules, bank_digest
from veriflow.store.postgres_store import PostgresStateStore
from veriflow.store.sqlite_store import SQLiteStateStore

REASON = "empty_candidate_after_calibration"


async def reject_retired(
    db: PostgresStateStore | SQLiteStateStore,
    expected: RunRecord,
    anchors: list[str],
    outcomes: dict[str, bool],
    picked: dict[str, list[str]],
) -> tuple[GateVerdict, dict[str, Any]]:
    """An admission failure has no measured gate pairs, even if scores are all false."""
    rid, version = expected.run_id, expected.rsi_version
    cfg = expected.config_json
    baseline = checked_baseline(cfg)
    tag = cfg["bank_digest"]
    ids = cfg["task_ids"]
    require(
        bool(ids)
        and len(set(ids)) == len(ids)
        and set(ids) == outcomes.keys() == picked.keys()
        and all(type(v) is bool for v in outcomes.values())
        and all(len(v) == len(set(v)) <= 3 for v in picked.values())
        and bool(anchors)
        and len(anchors) == len(set(anchors))
        and not set(ids).intersection(anchors)
        and expected.dataset_split == DatasetSplit.EVOLUTION
        and expected.mode == RunMode.GATED_RSI
        and cfg["rsi_stage"] == "calibration"
        and bool(cfg["policy_sha256"]),
        "Inconsistent calibration scope",
    )
    audit_id = "retired-" + hashlib.sha256((rid + tag).encode()).hexdigest()[:20]
    async with db._transaction() as tx:
        run = await db._lock_run(tx, rid)
        require(
            run.status == "completed"
            and run.dataset_split == expected.dataset_split
            and run.mode == expected.mode
            and run.config_json == cfg
            and run.model_name == expected.model_name
            and run.rsi_version == version,
            "Unexpected calibration run",
        )
        await _lock_bank(tx)
        rules = await _rules(tx, version, False)
        initial = [
            r.model_copy(update=dict(active=True, inject_count=0, pass_after_inject=0))
            for r in rules
        ]
        require(
            bool(rules)
            and bank_digest(initial) == tag
            and {r.source_task_id for r in rules} <= set(ids),
            "Missing or changed candidate",
        )
        tasks = await (
            await tx.execute(
                "SELECT task_id,final_passed,status,failure_category FROM tasks WHERE run_id=?"
                + tx.lock,
                rid,
            )
        ).fetchall()
        require(
            len(tasks) == len(ids)
            and all(
                t["final_passed"] is not None
                and t["status"] == ("SUCCEEDED" if t["final_passed"] else "FAILED")
                and t["failure_category"] != "SANDBOX_ERROR"
                and outcomes.get(t["task_id"]) == bool(t["final_passed"])
                for t in tasks
            ),
            "Calibration outcomes changed",
        )
        injected = await (
            await tx.execute(
                "SELECT task_id,exp_id,settled FROM experience_injections WHERE run_id=?" + tx.lock,
                rid,
            )
        ).fetchall()
        require(
            {(x["task_id"], x["exp_id"], x["settled"]) for x in injected}
            == {(t, i, 1) for t, items in picked.items() for i in items}
            and set().union(*picked.values()) == {r.exp_id for r in rules},
            "Missing or unsettled injections",
        )
        retired = []
        for r in rules:
            votes = [outcomes[t] for t, items in picked.items() if r.exp_id in items]
            before = sum(baseline[t] for t, items in picked.items() if r.exp_id in items)
            require(
                r.exp_id not in picked[r.source_task_id]
                and r.inject_count == len(votes) >= 5
                and r.pass_after_inject == sum(votes)
                and retire(len(votes), sum(votes), before)
                and not r.active,
                "Candidate still eligible or incorrect utility",
            )
            retired.append(
                dict(
                    exp_id=r.exp_id,
                    source=r.source_task_id,
                    count=r.inject_count,
                    passes=r.pass_after_inject,
                    score=r.utility_score,
                    baseline_passes=before,
                    baseline_rate_on_injected=before / len(votes),
                    lift=(sum(votes) - before) / len(votes),
                    active=False,
                )
            )
        details = dict(
            kind="pre_gate_rejection",
            policy_sha256=cfg["policy_sha256"],
            calibration=rid,
            input_digest=tag,
            planned_anchor_ids=anchors,
            executed_pairs=0,
            retired=retired,
            measured=False,
            rounds=[],
            aa_rate=None,
            bb_rate=None,
            repeated_gains=None,
            measured_net_gain=None,
            measured_regressions=None,
            target=None,
        )
        old = await tx.one("SELECT * FROM gate_audits WHERE audit_id=?", audit_id)
        state = await tx.one("SELECT * FROM experience_versions WHERE version_tag=?", version)
        if old:
            require(
                state
                and state["state"] == "rejected"
                and state["digest"] == tag
                and not old["approved"]
                and old["reason"] == REASON
                and json.loads(old["details_json"]) == details,
                "Inconsistent earlier decision",
            )
            return GateVerdict.model_validate(dict(old)), details
        require(not state, "Version already closed")
        # Non-null legacy integer fields count the zero observations. The JSON marks all rates N/A.
        decision = GateVerdict(
            audit_id=audit_id,
            baseline_version="v0",
            candidate_version=version,
            anchor_total=0,
            newly_passed=0,
            regressed=0,
            net_gain=0,
            approved=False,
            reason=REASON,
        )
        await _audit(tx, decision, details)
        await tx.execute("INSERT INTO experience_versions VALUES(?,?,'rejected')", version, tag)
        return decision, details


async def close() -> None:
    plan = Plan.load(TaskCatalog(cycle=True))
    require(plan.config() == json.loads((ROOT / "plan.json").read_bytes()), "Plan changed")
    require(
        not (ROOT / "gate.db").exists()
        and not (ROOT / "paired.json").exists()
        and (ROOT / "calibration.db").is_file(),
        "Unexpected gate work or missing calibration",
    )
    prior = json.loads((ROOT / "distill.json").read_bytes())
    require(prior["policy"] == plan.policy, "Wrong prior policy")
    batch = BatchBudget.for_stage(ROOT, "calibration", plan.mandatory("calibration"))
    expected = plan.runs("calibration", prior["digest"])[0]
    url = verify_compose().veriflow_database_url
    db = PostgresStateStore(make_conninfo(url, options=f"-csearch_path={SCHEMA},public"))
    await db.init()
    try:
        async with db._transaction() as tx:
            row = await tx.one("SELECT current_schema() AS name")
            require(
                row["name"] == SCHEMA
                and not await tx.one("SELECT 1 FROM runs WHERE run_id<>?", CAL),
                "Unexpected database or other runs",
            )
        run = await db.get_run(CAL)
        if (
            not run
            or run.dataset_split != DatasetSplit.EVOLUTION
            or run.config_json != expected.config_json
        ):
            raise ValueError("Missing approved calibration")
        arm = await audit_arm(db, run, batch)
        keys = {
            f"{CAL}/{s.task_id}/{s.step_idx}/{s.phase.value}"
            for s in await db.list_steps(CAL)
            if s.prompt_tokens
        }
        picks = {}
        for tid in plan.evidence:
            chosen = await db.retrieval_snapshot(CAL, tid)
            if chosen is None:
                raise ValueError("Missing selection")
            picks[tid] = [r.exp_id for r in chosen]
            keys.add(f"recall/{CAL}/{tid}/rerank")
        keys.update(plan.query_batches(expected))
        ledger = accounting(batch, keys)
        outcomes = {t["task_id"]: t["passed"] for t in arm["tasks"]}
        verdict, details = await reject_retired(db, expected, plan.anchors, outcomes, picks)
        gate: dict[str, Any] = dict(
            policy=plan.policy,
            status="not_run",
            verdict=verdict.model_dump(mode="json"),
            admission=details,
            comparison=None,
            arms=[],
            selections={},
            ledger=dict(calls=0, estimated_usd=0, by_model={}),
        )
        cal = dict(
            policy=plan.policy,
            status="all_retired",
            arms=[arm],
            utility=details["retired"],
            selections={CAL: picks},
            ledger=ledger,
            digest=None,
            active_count=0,
        )
        for name, record in (("gate", gate), ("calibration", cal)):
            path = ROOT / (name + ".json")
            if path.exists():
                prior_record = json.loads(path.read_bytes())
                require(
                    all(prior_record.get(k) == v for k, v in record.items()),
                    "Receipt already exists and differs",
                )
            else:
                dump(path, record)
        print("Calibration exported", len(outcomes), "tasks", len(details["retired"]), "retired")
        print("Admission", verdict.audit_id, REASON, "approved=False anchor_executions=0 rates=N/A")
        print("No additional provider requests, suite reads or task executions.")
    finally:
        await db.close()


if __name__ == "__main__":
    os.umask(0o077)
    with (ROOT / "stage.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        asyncio.run(close())
