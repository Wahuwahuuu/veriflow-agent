"""Calibrated per-task estimates and a separate SQLite ledger for controlled batches."""

from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

from veriflow.schemas import LLMResponse

# Internal planning rates in USD per 1K tokens, not an invoice.
_MODEL_PRICE_PER_1K = {
    "qwen-plus": (0.0004, 0.0012),
    "qwen-flash": (0.0001, 0.0003),
    "qwen-max": (0.0020, 0.0060),
}
_MICRO = 1_000_000


class BudgetExceeded(RuntimeError):
    """A per-task refusal. The current candidate should still be scored."""


class BatchBudgetExhausted(RuntimeError):
    """Suspend dispatch before a request. Do not score partial tasks."""


def estimate_cost_usd(model: str, prompt_tokens: int, completion_tokens: int) -> float:
    input_rate, output_rate = _MODEL_PRICE_PER_1K.get(model, (0.0005, 0.0015))
    return round((prompt_tokens * input_rate + completion_tokens * output_rate) / 1000, 6)


def estimated_request_tokens(messages: list[dict[str, str]], max_tokens: int) -> int:
    """M2 calibration for ordinary Python prompts. Keep the full output allowance."""
    content = "".join(m["content"] for m in messages)
    size = len(content.encode())
    # UTF-8 bytes minus the number of ASCII characters gives non-ASCII byte mass.
    dense = 5 * (size - len(content.encode("ascii", "ignore"))) > size
    special = size > 32768 or dense or re.search(r"\S{256}|[\x00-\x08\x0b\x0c\x0e-\x1f]", content)
    return 32 + 16 * len(messages) + (size if special else (3 * size + 9) // 10) + max_tokens


def request_cost_bound(model: str, messages: list[dict[str, str]], max_tokens: int) -> float:
    """Hold a conservative byte ceiling for money until real usage arrives."""
    prompt = 32 + sum(16 + len(m["content"].encode()) for m in messages)
    return estimate_cost_usd(model, prompt, max_tokens)


def _micro(value: float) -> int:
    if not math.isfinite(value) or value < 0:
        raise ValueError("Invalid charge")
    return round(value * _MICRO)


@dataclass(frozen=True)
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
    """Rate and request limits shared across concurrent callers and restarts.

    Persist only accounting fields. An ambiguous provider outcome retains its hold
    and blocks unattended replay. No transaction spans a network call.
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
        self._paused = False
        self.max_calls = max_calls
        self.max_usd = max_usd
        self._mandatory = {k: _micro(v) for k, v in (mandatory or {}).items()}
        digest = hashlib.sha256(json.dumps(self._mandatory, sort_keys=True).encode()).hexdigest()
        limits = (max_calls, _micro(max_usd), digest)
        with self._transaction() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS limits(
                id INTEGER PRIMARY KEY CHECK(id=1), calls INTEGER, micros INTEGER, digest TEXT)""")
            db.execute("""CREATE TABLE IF NOT EXISTS charges(
                key TEXT PRIMARY KEY, model TEXT NOT NULL, reserved_micros INTEGER NOT NULL,
                state TEXT NOT NULL CHECK(state IN ('RESERVED','SETTLED')),
                prompt_tokens INTEGER, completion_tokens INTEGER, cost_micros INTEGER,
                thinking INTEGER DEFAULT 0, fallback INTEGER DEFAULT 0)""")
            db.execute("INSERT OR IGNORE INTO limits VALUES (1,?,?,?)", limits)
            if db.execute("SELECT calls,micros,digest FROM limits").fetchone() != limits:
                raise ValueError("Budget configuration differs from persisted limits")
            if db.execute("SELECT 1 FROM charges WHERE state='RESERVED' LIMIT 1").fetchone():
                raise RuntimeError("Unsettled provider request. Reconcile before resuming.")

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    @property
    def charges(self) -> list[Charge]:
        with closing(sqlite3.connect(self.path)) as db:
            return [
                Charge(
                    key,
                    model,
                    reserved / _MICRO,
                    p,
                    c,
                    cost / _MICRO if cost is not None else None,
                    bool(thinking),
                    bool(fallback),
                )
                for key, model, reserved, p, c, cost, thinking, fallback in db.execute(
                    """SELECT key,model,reserved_micros,prompt_tokens,completion_tokens,
                    cost_micros,thinking,fallback FROM charges ORDER BY rowid"""
                )
            ]

    @property
    def estimated_usd(self) -> float:
        with closing(sqlite3.connect(self.path)) as db:
            amount = db.execute(
                "SELECT COALESCE(SUM(COALESCE(cost_micros,reserved_micros)),0) FROM charges"
            ).fetchone()[0]
            return float(amount) / _MICRO

    def pause(self) -> None:
        self._paused = True

    def reserve(self, key: str, model: str, estimated_usd: float) -> Charge:
        if self._paused:
            raise BatchBudgetExhausted("dispatch_paused")
        amount = _micro(estimated_usd)
        with self._transaction() as db:
            spent = dict(
                db.execute("SELECT key, COALESCE(cost_micros,reserved_micros) FROM charges")
            )
            if key in spent:
                raise RuntimeError("Request already billed or in flight without a checkpoint")
            future = self._mandatory.keys() - spent.keys() - {key}
            if len(spent) + 1 + len(future) > self.max_calls:
                raise BatchBudgetExhausted("batch_calls")
            protected = sum(self._mandatory[k] for k in future)
            if sum(spent.values()) + amount + protected > _micro(self.max_usd):
                raise BatchBudgetExhausted("batch_cost")
            db.execute(
                "INSERT INTO charges(key,model,reserved_micros,state) VALUES(?,?,?,'RESERVED')",
                (key, model, amount),
            )
        return Charge(key, model, amount / _MICRO)

    def settle(self, charge: Charge, response: LLMResponse) -> None:
        usage = response.usage
        if usage.prompt_tokens <= 0 or usage.completion_tokens < 0:
            raise RuntimeError("Missing provider usage")
        cost = _micro(usage.estimated_cost_usd)
        with self._transaction() as db:
            updated = db.execute(
                """UPDATE charges SET state='SETTLED', prompt_tokens=?, completion_tokens=?,
                cost_micros=?, thinking=?, fallback=?, model=?
                WHERE key=? AND model=? AND reserved_micros=? AND state='RESERVED'""",
                (
                    usage.prompt_tokens,
                    usage.completion_tokens,
                    cost,
                    response.thinking_enabled,
                    response.used_fallback,
                    response.model,
                    charge.key,
                    charge.model,
                    _micro(charge.estimated_reserved_usd),
                ),
            )
            if updated.rowcount != 1:
                raise RuntimeError("Unknown or already settled reservation")
        if response.model != charge.model or response.used_fallback:
            raise RuntimeError("Unexpected model change in controlled experiment")
        if cost > _micro(charge.estimated_reserved_usd):
            raise RuntimeError("Provider usage exceeded reservation. Stop this experiment.")
