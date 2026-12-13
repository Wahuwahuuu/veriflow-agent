"""Two pre-registered, complete EVOLUTION comparisons. Never select the better trial."""

from __future__ import annotations

import hashlib
from typing import Any

from veriflow.protocols import ExperienceStore
from veriflow.schemas import (
    DatasetSplit,
    FailureCategory,
    GateVerdict,
    RunMode,
    RunRecord,
    TaskStatus,
)

Scores = dict[str, bool]
ANCHOR_HASH = "7f2ae3df287023c2d6ea6e32bf0ce6d6adfaaedb2c4f77950095ae1d02f26148"


def population_hash(ids: list[str]) -> str:
    return hashlib.sha256("\n".join(sorted(ids)).encode()).hexdigest()


def compare_pairs(ids: list[str], scores: list[Scores]) -> dict[str, Any]:
    if (
        not ids
        or len(set(ids)) != len(ids)
        or any(not k for k in ids)
        or len(scores) != 4
        or any(
            set(row) != set(ids) or any(type(v) is not bool for v in row.values()) for row in scores
        )
    ):
        raise ValueError("Nonempty, complete and identical registered anchors required")
    if any(k.startswith("BigCodeBench/") for k in ids) and population_hash(ids) != ANCHOR_HASH:
        raise ValueError("Unregistered benchmark anchors")
    rounds: list[dict[str, Any]] = []
    for a, b in (scores[:2], scores[2:]):
        gains = [k for k in ids if not a[k] and b[k]]
        losses = [k for k in ids if a[k] and not b[k]]
        rounds.append(
            dict(
                baseline=sum(a.values()),
                candidate=sum(b.values()),
                gains=gains,
                losses=losses,
                newly_passed=len(gains),
                regressed=len(losses),
                net_gain=len(gains) - len(losses),
            )
        )
    a_change = [k for k in ids if scores[0][k] != scores[2][k]]
    b_change = [k for k in ids if scores[1][k] != scores[3][k]]
    repeated = sorted(set(rounds[0]["gains"]) & set(rounds[1]["gains"]))
    reasons = []
    if any(r["regressed"] for r in rounds):
        reasons.append("regression")
    if any(r["net_gain"] <= 0 for r in rounds):
        reasons.append("nonpositive_gain")
    if not repeated:
        reasons.append("no_repeated_gain")
    return dict(
        anchor_ids=ids,
        anchor_sha256=population_hash(ids),
        scores=scores,
        rounds=rounds,
        repeated_gains=repeated,
        aa=a_change,
        bb=b_change,
        aa_rate=len(a_change) / len(ids),
        bb_rate=len(b_change) / len(ids),
        approved=not reasons,
        reasons=reasons,
    )


def check_registration(
    runs: list[RunRecord], anchor_ids: list[str], baseline: str, candidate: str, digest: str
) -> str:
    if not baseline or not candidate or candidate == baseline or not digest:
        raise ValueError("Invalid gate versions")
    if len(runs) != 4 or len({r.run_id for r in runs}) != 4:
        raise ValueError("Distinct runs required")
    policies = []
    for i, run in enumerate(runs):
        if run.dataset_split != DatasetSplit.EVOLUTION or run.status != "completed":
            raise ValueError("Incomplete or non-EVOLUTION run")
        cfg = run.config_json
        if (
            run.mode != (RunMode.GATED_RSI if i % 2 else RunMode.HARNESS)
            or run.rsi_version != (candidate if i % 2 else baseline)
            or cfg.get("task_ids") != anchor_ids
            or cfg.get("rsi_stage") != "gate"
            or cfg.get("bank_digest") != digest
            or cfg.get("round") != 1 + i // 2
            or cfg.get("reuse_retrieval") != (runs[1].run_id if i == 3 else None)
            or not cfg.get("policy_sha256")
        ):
            raise ValueError("Inconsistent registered gate configuration")
        policies.append(
            (
                run.model_name,
                {k: v for k, v in cfg.items() if k not in ("round", "reuse_retrieval")},
            )
        )
    if any(p != policies[0] for p in policies):
        raise ValueError("Gate policy drift")
    return str(runs[0].config_json["policy_sha256"])


def paired_verdict(
    evidence: dict[str, Any], baseline: str, candidate: str, digest: str
) -> GateVerdict:
    # Count reproducible gains and distinct regressed anchors. Keep all round data in the audit.
    losses = set().union(*(r["losses"] for r in evidence["rounds"]))
    gains = len(evidence["repeated_gains"])
    return GateVerdict(
        audit_id="gate-" + hashlib.sha256((candidate + digest).encode()).hexdigest()[:20],
        baseline_version=baseline,
        candidate_version=candidate,
        anchor_total=len(evidence["anchor_ids"]),
        newly_passed=gains,
        regressed=len(losses),
        net_gain=gains - len(losses),
        approved=evidence["approved"],
        reason="confirmed" if evidence["approved"] else ",".join(evidence["reasons"]),
    )


class RegressionGate:
    def __init__(self, store: ExperienceStore):
        self._store = store

    async def evaluate_and_promote(
        self,
        *,
        candidate_version: str,
        target_version: str,
        baseline_version: str,
        anchor_ids: list[str] | None = None,
        run_ids: tuple[str, ...] = (),
        digest: str = "",
        baseline_pass_map: Scores | None = None,
        candidate_pass_map: Scores | None = None,
        allow_zero_net_gain: bool = False,
    ) -> GateVerdict:
        # Never trust caller-supplied Boolean maps or a legacy policy override.
        if (
            allow_zero_net_gain
            or baseline_pass_map is not None
            or candidate_pass_map is not None
            or not anchor_ids
            or len(run_ids) != 4
            or len(set(run_ids)) != 4
            or not digest
        ):
            raise ValueError("Gate requires four persisted runs and a registered population")
        scores: list[Scores] = []
        runs = []
        for rid in run_ids:
            run = await self._store.get_run(rid)
            if run is None or run.dataset_split != DatasetSplit.EVOLUTION:
                raise ValueError("Missing or non-EVOLUTION run")
            runs.append(run)
            results = {}
            for task in await self._store.list_tasks(rid):
                if (
                    task.task_id in results
                    or task.final_passed is None
                    or task.status
                    != (TaskStatus.SUCCEEDED if task.final_passed else TaskStatus.FAILED)
                    or task.failure_category == FailureCategory.SANDBOX_ERROR
                ):
                    raise ValueError("Invalid gate task outcome")
                results[task.task_id] = task.final_passed
            scores.append(results)
        policy = check_registration(runs, anchor_ids, baseline_version, candidate_version, digest)
        evidence = compare_pairs(anchor_ids, scores)
        evidence.update(run_ids=list(run_ids), policy_sha256=policy)
        verdict = paired_verdict(evidence, baseline_version, candidate_version, digest)
        await self._store.commit_gate(
            verdict, target_version=target_version, digest=digest, evidence=evidence
        )
        return verdict
