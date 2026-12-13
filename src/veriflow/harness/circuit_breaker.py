"""Multi-layer circuit breakers preventing token burn and identical-error infinite loops."""

from __future__ import annotations

from dataclasses import dataclass

from veriflow.observability.metrics import CIRCUIT_BREAKER_TRIPS_TOTAL


@dataclass
class BreakerDecision:
    tripped: bool
    reason: str = ""
    diagnostic_hint: str = ""


class HarnessCircuitBreaker:
    """Tracks per-task token/cost budgets, repeated error signatures, and no-op diffs."""

    def __init__(
        self,
        *,
        max_tokens: int = 16000,
        max_cost_usd: float = 0.10,
        repeat_error_limit: int = 2,
    ):
        self._max_tokens = max_tokens
        self._max_cost_usd = max_cost_usd
        self._repeat_error_limit = repeat_error_limit
        self._error_history: list[str] = []
        self._last_code_normalized: str = ""

    def seed_from_history(self, error_signatures: list[str], last_code: str = "") -> None:
        """Restore breaker state when resuming from PostgreSQL/SQLite step checkpoints."""
        self._error_history = [sig for sig in error_signatures if sig]
        self._last_code_normalized = last_code.strip()

    def check_budget(self, total_tokens: int, total_cost_usd: float) -> BreakerDecision:
        if total_tokens > self._max_tokens:
            reason = f"token_budget_exceeded:{total_tokens}>{self._max_tokens}"
            CIRCUIT_BREAKER_TRIPS_TOTAL.labels(reason="token_budget").inc()
            return BreakerDecision(tripped=True, reason=reason)
        if total_cost_usd > self._max_cost_usd:
            reason = f"cost_budget_exceeded:${total_cost_usd:.4f}>${self._max_cost_usd:.4f}"
            CIRCUIT_BREAKER_TRIPS_TOTAL.labels(reason="cost_budget").inc()
            return BreakerDecision(tripped=True, reason=reason)
        return BreakerDecision(tripped=False)

    def check_step_progress(self, error_signature: str, current_code: str) -> BreakerDecision:
        normalized = current_code.strip()
        if self._last_code_normalized and normalized == self._last_code_normalized:
            reason = "noop_code_diff_detected"
            CIRCUIT_BREAKER_TRIPS_TOTAL.labels(reason="noop_diff").inc()
            return BreakerDecision(
                tripped=True,
                reason=reason,
                diagnostic_hint="Previous edit produced an identical file. Stop retrying.",
            )
        self._last_code_normalized = normalized

        if error_signature:
            self._error_history.append(error_signature)
            recent = self._error_history[-self._repeat_error_limit :]
            if len(recent) >= self._repeat_error_limit and len(set(recent)) == 1:
                reason = f"repeated_error_signature:{error_signature}"
                CIRCUIT_BREAKER_TRIPS_TOTAL.labels(reason="repeated_error").inc()
                return BreakerDecision(
                    tripped=True,
                    reason=reason,
                    diagnostic_hint=(
                        f"Identical failure signature ({error_signature}) repeated "
                        f"{self._repeat_error_limit} times consecutively."
                    ),
                )
        return BreakerDecision(tripped=False)
