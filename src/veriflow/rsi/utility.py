"""Calibrate only on each rule's own, same-source-excluded injection subset."""

from __future__ import annotations

from typing import Any


def checked_baseline(config: dict[str, Any]) -> dict[str, bool]:
    ids = config.get("task_ids")
    scores = config.get("m4_passed")
    if (
        not isinstance(ids, list)
        or not ids
        or any(not isinstance(t, str) or not t for t in ids)
        or len(set(ids)) != len(ids)
        or not isinstance(scores, dict)
        or set(ids) != scores.keys()
        or any(type(v) is not bool for v in scores.values())
    ):
        raise ValueError("Incomplete or inconsistent M4 calibration baseline")
    return scores


def retire(count: int, passed: int, baseline_passed: int) -> bool:
    if not 0 <= passed <= count or not 0 <= baseline_passed <= count:
        raise ValueError("Invalid calibration counters")
    # Both rates have the same denominator. Compare integer numerators without rounding.
    return count >= 5 and (passed < baseline_passed or passed == baseline_passed == 0)
