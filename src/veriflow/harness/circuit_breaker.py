"""Per-task request and progress guards. The blind result is independent of stops."""

from __future__ import annotations

from dataclasses import dataclass

from veriflow.observability.metrics import CIRCUIT_BREAKER_TRIPS_TOTAL

_REPEAT_HINT = (
    "The previous repair left the same failure. Re-check the public contract and the "
    "first incorrect intermediate value. Change the approach instead of repeating the edit."
)


@dataclass(frozen=True)
class BreakerDecision:
    tripped: bool = False
    reason: str = ""
    diagnostic_hint: str = ""


def trip(reason: str) -> BreakerDecision:
    CIRCUIT_BREAKER_TRIPS_TOTAL.labels(reason=reason.partition(":")[0]).inc()
    return BreakerDecision(tripped=True, reason=reason)


class HarnessCircuitBreaker:
    """Count consecutive failures only. A missing signature breaks the streak."""

    def __init__(
        self, *, max_tokens: int = 16000, max_cost_usd: float = 0.10, repeat_error_limit: int = 3
    ):
        self._max_tokens = max_tokens
        self._max_cost_usd = max_cost_usd
        self._repeat_error_limit = repeat_error_limit
        self._signature = ""
        self._streak = 0
        self._last_code_normalized = ""

    def _observe(self, signature: str) -> None:
        if not signature or signature != self._signature:
            self._streak = 0
        self._signature = signature
        if signature:
            self._streak += 1

    def seed_from_history(self, error_signatures: list[str], last_code: str = "") -> None:
        self._observe("")
        for signature in error_signatures:
            self._observe(signature)
        self._last_code_normalized = last_code.strip()

    def check_budget(self, total_tokens: int, total_cost_usd: float) -> BreakerDecision:
        if total_tokens >= self._max_tokens:
            return trip(f"token_budget:{total_tokens}>={self._max_tokens}")
        if total_cost_usd >= self._max_cost_usd:
            return trip(f"cost_budget:{total_cost_usd:.6f}>={self._max_cost_usd:.6f}")
        return BreakerDecision()

    def check_step_progress(self, error_signature: str, current_code: str) -> BreakerDecision:
        normalized = current_code.strip()
        noop = bool(self._last_code_normalized) and normalized == self._last_code_normalized
        self._last_code_normalized = normalized
        self._observe(error_signature)
        if self._streak >= self._repeat_error_limit:
            return trip(f"repeated_error_signature:{error_signature}")
        # Give the second identical failure one diagnostic repair even after a no-op.
        if self._streak == 2:
            return BreakerDecision(diagnostic_hint=_REPEAT_HINT)
        if noop:
            return trip("noop_code_diff_detected")
        return BreakerDecision()
