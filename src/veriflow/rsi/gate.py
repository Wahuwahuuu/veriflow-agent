"""Strict Regression Gate preventing noisy experiences from degrading pass rates."""

from __future__ import annotations

import uuid

from veriflow.protocols import StateStore
from veriflow.schemas import GateVerdict


class RegressionGate:
    """Approves candidate experience promotion ONLY if net gain > 0 AND regressions == 0."""

    def __init__(self, store: StateStore):
        self._store = store

    async def evaluate_and_promote(
        self,
        *,
        baseline_pass_map: dict[str, bool],
        candidate_pass_map: dict[str, bool],
        baseline_version: str,
        candidate_version: str,
        target_version: str,
        allow_zero_net_gain: bool = False,
    ) -> GateVerdict:
        common_ids = sorted(set(baseline_pass_map) & set(candidate_pass_map))
        newly_passed = sum(
            1 for tid in common_ids if (not baseline_pass_map[tid]) and candidate_pass_map[tid]
        )
        regressed = sum(
            1 for tid in common_ids if baseline_pass_map[tid] and (not candidate_pass_map[tid])
        )
        net_gain = newly_passed - regressed

        if regressed > 0:
            approved = False
            reason = f"REJECTED: {regressed} previously passing anchor task(s) regressed."
        elif net_gain > 0 or (allow_zero_net_gain and net_gain == 0):
            approved = True
            reason = f"APPROVED: +{newly_passed} newly passed with 0 regressions."
        else:
            approved = False
            reason = f"REJECTED: zero net gain (newly_passed={newly_passed}, regressed=0)."

        verdict = GateVerdict(
            audit_id=f"gate-{uuid.uuid4().hex[:10]}",
            candidate_version=candidate_version,
            baseline_version=baseline_version,
            anchor_total=len(common_ids),
            newly_passed=newly_passed,
            regressed=regressed,
            net_gain=net_gain,
            approved=approved,
            reason=reason,
        )
        await self._store.record_gate_audit(verdict)
        if approved:
            await self._store.promote_experiences(candidate_version, target_version)
        return verdict
