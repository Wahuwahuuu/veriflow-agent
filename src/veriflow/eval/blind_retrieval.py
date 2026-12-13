"""Precompute immutable blind selections without writing to the experience store."""

from __future__ import annotations

import json
import math
import time
from pathlib import Path
from typing import Any

from veriflow.eval.blind_bank import ShadowBank
from veriflow.eval.blind_plan import BATCH, CALLS, SHADOW, USD, check_file, digest, runs
from veriflow.eval.report import require
from veriflow.llm.budget import BatchBudget, request_cost_bound, retrieval_quote
from veriflow.llm.prompts import (
    MEMORY_BYTES,
    build_initial_codegen_messages,
    build_selftest_messages,
)
from veriflow.protocols import MeteredEmbedding, MeteredReranker
from veriflow.rsi.artifacts import dump
from veriflow.rsi.retriever import (
    MIN_RERANK_SCORE,
    HybridExperienceRetriever,
    domain_match,
    public_query,
)
from veriflow.schemas import BenchmarkTask, ExperienceRule, RunMode

Banks = dict[str, dict[str, ExperienceRule]]
Picks = dict[tuple[str, str], list[ExperienceRule]]


def batches(tasks: list[BenchmarkTask]) -> dict[str, dict[str, str]]:
    return {
        f"queries/m5b/{i // BATCH}": {
            f"recall/m5b-shadow/{t.task_id}": public_query(t.instruct_prompt)
            for t in tasks[i : i + BATCH]
        }
        for i in range(0, len(tasks), BATCH)
    }


def mandatory(tasks: list[BenchmarkTask]) -> dict[str, float]:
    """Reserve every non-repair request before allowing extra repair calls."""
    protected = {}
    for record in runs(tasks, "preflight"):
        for t in tasks:
            prefix = f"{record.run_id}/{t.task_id}/0/"
            messages = build_initial_codegen_messages(t.instruct_prompt)
            if record.mode in (RunMode.NAIVE_MEMORY, RunMode.GATED_RSI):
                messages[-1]["content"] += "x" * MEMORY_BYTES
            protected[prefix + "generate"] = request_cost_bound("qwen-plus", messages, 2048)
            if record.mode != RunMode.ZERO_SHOT:
                protected[prefix + "self_test"] = request_cost_bound(
                    "qwen-plus", build_selftest_messages(t.instruct_prompt), 2048
                )
    for key, queries in batches(tasks).items():
        protected[key] = retrieval_quote("".join(queries.values()))
        for item, q in queries.items():
            protected[item + "/rerank"] = retrieval_quote(q, ["x" * 320] * 12)
    require(
        len(protected) + 9 * len(tasks) <= CALLS and round(sum(protected.values()), 6) <= USD,
        "Insufficient budget",
    )
    return protected


class TimedRank:
    def __init__(self, provider: MeteredReranker):
        self.provider = provider
        self.ms = 0.0

    async def rerank_with_usage(
        self, query: str, documents: list[str], top_n: int
    ) -> tuple[list[tuple[int, float]], int]:
        start = time.perf_counter()
        output = await self.provider.rerank_with_usage(query, documents, top_n)
        self.ms = (time.perf_counter() - start) * 1000
        return output

    async def rerank(
        self, query: str, documents: list[str], top_n: int = 3
    ) -> list[tuple[int, float]]:
        raise RuntimeError("Unmetered ranking is disabled")


def eligible(
    task: BenchmarkTask, records: list[dict[str, Any]], rules: dict[str, ExperienceRule]
) -> list[str]:
    require(len(records) == len({r["exp_id"] for r in records}) == 12, "Incomplete ranking")
    require(
        records == sorted(records, key=lambda r: (-r["score"], r["exp_id"])), "Ranking order drift"
    )
    chosen = []
    for row in records:
        exp = rules[row["exp_id"]]
        ok = domain_match(exp.lib_tags, task.libs)
        first, rel = row["first"], row["relevance"]
        require(
            0 <= rel <= 1
            and math.isfinite(first)
            and row["score"] == round(0.7 * rel + 0.3 * first, 12)
            and row["domain_match"] == ok
            and row["eligible"] == (ok and rel >= MIN_RERANK_SCORE),
            "Invalid ranking",
        )
        if row["eligible"]:
            chosen.append(exp.exp_id)
    return chosen[:3]


async def selections(
    root: Path,
    tasks: list[BenchmarkTask],
    bank: ShadowBank,
    banks: Banks,
    embedding: MeteredEmbedding,
    reranker: MeteredReranker,
    budget: BatchBudget,
    policy: str,
) -> tuple[Picks, dict[str, Any]]:
    """Only IDs, numeric scores and timing records enter the restricted local cache."""
    require(
        not set(t.task_id for t in tasks).intersection(
            r.source_task_id for rules in banks.values() for r in rules.values()
        ),
        "Bank overlaps blind population",
    )
    require(
        {tag: len(items) for tag, items in banks.items()} == {"naive-v1": 33, SHADOW: 22},
        "Bank cardinality mismatch",
    )
    timer = TimedRank(reranker)
    retriever = HybridExperienceRetriever(
        store=bank, embedding=embedding, reranker=timer, budget=budget
    )
    cache = root / "retrieval"
    cache.mkdir(exist_ok=True, mode=0o700)
    charges = {c.key for c in budget.charges}
    stats: dict[str, Any] = {"batches_ms": [], "naive": [], "shadow": []}
    for batch, queries in batches(tasks).items():
        path = cache / (digest(batch) + ".time")
        start = time.perf_counter()
        await retriever.prefetch(cache, batch, queries)
        if batch not in charges:
            dump(path, (time.perf_counter() - start) * 1000)
        stats["batches_ms"].append(json.loads(path.read_bytes()) if path.is_file() else None)
    picked: Picks = {}
    for task in tasks:
        for label, tag in (("naive", "naive-v1"), ("shadow", SHADOW)):
            tid = task.task_id
            key = f"recall/m5b-{label}/{tid}"
            rules = banks[tag]
            path = cache / (digest([policy, key]) + ".selection")
            saved = json.loads(path.read_bytes()) if path.exists() else None
            prior = key + "/rerank" in charges
            selected = None
            if not prior:
                require(not saved or tag == "naive-v1", "Selection without matching ledger")
                start = time.perf_counter()
                rows = await retriever.retrieve(
                    query=task.instruct_prompt,
                    lib_tags=task.libs,
                    version_tag=tag,
                    exclude_source=tid,
                    key=key,
                )
                elapsed = (time.perf_counter() - start) * 1000
                selected = [r.exp_id for r in rows]
            if tag == SHADOW:
                checked = eligible(task, retriever.ranking(key), rules)
                require(
                    selected is None or selected == checked, "Shadow result disagrees with scores"
                )
                selected = checked
            require(
                selected is not None and len(selected) == len(set(selected)) <= 3,
                "Invalid rule count",
            )
            assert selected is not None
            if saved is None:
                saved = dict(
                    policy=policy,
                    ids=selected,
                    total_ms=None if prior else elapsed,
                    pg_ms=None if prior or tag != SHADOW else bank.pg_ms,
                    rerank_ms=None if prior or tag != SHADOW else timer.ms,
                )
                dump(path, saved)
            require(
                saved["policy"] == policy and saved["ids"] == selected,
                "Selection changed on resume",
            )
            applied = [rules[eid] for eid in selected]
            require(
                all(r.active and r.version_tag == tag and r.source_task_id != tid for r in applied),
                "Cross-version injection",
            )
            build_initial_codegen_messages(task.instruct_prompt, applied)
            picked[("m5b-" + label, tid)] = applied
            stats[label].append(saved)
    # One immutable receipt binds all injected rule IDs to the execution policy, not to scores.
    receipt = root / "selections.json"
    fingerprint = dict(
        policy=policy,
        digest=digest(
            [[rid, tid, [r.exp_id for r in rows]] for (rid, tid), rows in sorted(picked.items())]
        ),
    )
    if receipt.exists():
        check_file(receipt, fingerprint)
    else:
        require(
            not any(k.startswith("m5b-") for k in charges), "Missing committed selection receipt"
        )
        dump(receipt, fingerprint)
    expected = set(batches(tasks)) | {f"recall/m5b-shadow/{t.task_id}/rerank" for t in tasks}
    require(
        {c.key for c in budget.charges if c.key.startswith(("queries/", "recall/"))} == expected,
        "Unbilled retrieval",
    )
    return picked, stats
