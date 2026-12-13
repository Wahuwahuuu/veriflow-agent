"""Usage-based cost estimates and pre-request limits. No tokenizer or provider calls."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path

from veriflow.schemas import LLMResponse

# Internal planning rates in USD per 1K tokens, not an invoice.
_MODEL_PRICE_PER_1K = {
    "qwen-plus": (0.0004, 0.0012),
    "qwen-flash": (0.0001, 0.0003),
    "qwen-max": (0.0020, 0.0060),
}


class BudgetExceeded(RuntimeError):
    """A request was refused before submission."""


def estimate_cost_usd(model: str, prompt_tokens: int, completion_tokens: int) -> float:
    input_rate, output_rate = _MODEL_PRICE_PER_1K.get(model, (0.0005, 0.0015))
    return round((prompt_tokens * input_rate + completion_tokens * output_rate) / 1000, 6)


def estimated_request_tokens(messages: list[dict[str, str]], max_tokens: int) -> int:
    """Conservative UTF-8 byte allowance plus chat framing and the entire output cap."""
    return 32 + sum(16 + len(m["content"].encode()) for m in messages) + max_tokens


@dataclass
class Charge:
    key: str
    model: str
    estimated_reserved_usd: float
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    estimated_cost_usd: float | None = None
    thinking: bool = False
    fallback: bool = False


class BatchBudget:
    """Write-ahead reservations for a serial experiment across multiple invocations.

    Mandatory calls retain capacity even when early tasks consume many repairs.
    A crash or a missing usage response leaves the reservation charged.
    """

    def __init__(
        self,
        path: Path,
        *,
        max_calls: int,
        max_usd: float,
        mandatory: dict[str, float] | None = None,
    ):
        self.path = path
        self.max_calls = max_calls
        self.max_usd = max_usd
        self._mandatory = dict(mandatory or {})
        self.charges = (
            [Charge(**row) for row in json.loads(path.read_text())] if path.exists() else []
        )
        for charge in self.charges:
            self._mandatory.pop(charge.key, None)
        if any(c.estimated_cost_usd is None for c in self.charges):
            raise RuntimeError("Unsettled provider request. Reconcile before resuming.")

    @property
    def estimated_usd(self) -> float:
        return round(
            sum(
                c.estimated_reserved_usd if c.estimated_cost_usd is None else c.estimated_cost_usd
                for c in self.charges
            ),
            6,
        )

    def _persist(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps([asdict(c) for c in self.charges], indent=2) + "\n")
        os.replace(tmp, self.path)

    def reserve(self, key: str, model: str, estimated_usd: float) -> Charge:
        if any(c.key == key for c in self.charges):
            raise RuntimeError("Request already billed but missing its checkpoint")
        future = [amount for k, amount in self._mandatory.items() if k != key]
        if len(self.charges) + 1 + len(future) > self.max_calls:
            raise BudgetExceeded("batch_calls")
        if round(self.estimated_usd + estimated_usd + sum(future), 6) > self.max_usd:
            raise BudgetExceeded("batch_cost")
        charge = Charge(key, model, estimated_usd)
        self.charges.append(charge)
        self._mandatory.pop(key, None)
        self._persist()
        return charge

    def settle(self, charge: Charge, response: LLMResponse) -> None:
        charge.prompt_tokens = response.usage.prompt_tokens
        charge.completion_tokens = response.usage.completion_tokens
        charge.estimated_cost_usd = response.usage.estimated_cost_usd
        charge.thinking = response.thinking_enabled
        charge.fallback = response.used_fallback
        self._persist()
        if response.model != charge.model or response.used_fallback:
            raise RuntimeError("Unexpected model change in controlled experiment")
        if (
            charge.estimated_cost_usd > charge.estimated_reserved_usd
            or self.estimated_usd > self.max_usd
        ):
            raise RuntimeError("Provider usage exceeded reservation. Stop this experiment.")
