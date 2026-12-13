"""Single-candidate M5-A run plan, accounting keys and deterministic stage schedule."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from veriflow.eval.catalog import SHARD_SHA256, TaskCatalog
from veriflow.eval.report import require
from veriflow.llm.budget import (
    M5_LIMITS,
    V1_SPENT,
    request_cost_bound,
    retrieval_quote,
    stage_limits,
)
from veriflow.llm.prompts import (
    MEMORY_BYTES,
    build_initial_codegen_messages,
    build_selftest_messages,
)
from veriflow.rsi.artifacts import dump as dump
from veriflow.rsi.distiller import JUDGE_OUTPUT, Evidence, prepare
from veriflow.rsi.retriever import MIN_RERANK_SCORE, public_query
from veriflow.rsi.source import DB_SHA, REPORT_SHA, SEED, read_evolution
from veriflow.schemas import BenchmarkTask, DatasetSplit, RunMode, RunRecord

ROOT = Path("outputs/m5/m5a-v2")
SCHEMA = "vf_m5a_v2"
CAL = "m5a-v2-calibration"
GATE = ("m5a-v2-a1", "m5a-v2-b1", "m5a-v2-a2", "m5a-v2-b2")
IMAGE = "sha256:87f2025be594738b5d82c25fdfaac5260f8121c25882c3cbcd21d2e29137a234"


def policy_hash() -> str:
    digest = hashlib.sha256()
    for path in sorted(
        [
            *Path("src/veriflow").rglob("*.py"),
            Path("sql/schema.sql"),
            Path("scripts/run_rsi_cycle.py"),
            Path("scripts/close_empty_rsi.py"),
        ]
    ):
        digest.update(path.as_posix().encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()


@dataclass(frozen=True)
class Plan:
    tasks: dict[str, BenchmarkTask]
    evidence: dict[str, Evidence]
    anchors: list[str]
    policy: str
    baseline: dict[str, bool]

    @classmethod
    def load(cls, catalog: TaskCatalog) -> Plan:
        require(catalog.cycle, "Cycle-scoped catalog required")
        tasks = catalog.select(DatasetSplit.EVOLUTION)
        history, anchors = read_evolution(tasks)
        public = {t.task_id: t for t in tasks}
        evidence = {k: prepare(public[k], v) for k, v in history.items()}
        require(
            len(evidence) == 33 and len(anchors) == 16 and not set(anchors) & evidence.keys(),
            "Invalid split",
        )
        return cls(
            public,
            evidence,
            anchors,
            policy_hash(),
            {tid: items[-1].passed for tid, items in history.items()},
        )

    def runs(self, stage: str, digest: str) -> list[RunRecord]:
        if stage not in ("calibration", "gate"):
            raise ValueError("Unexpected evaluation stage")
        runs = []
        for i, rid in enumerate([CAL] if stage == "calibration" else GATE):
            memory = rid == CAL or i % 2 == 1
            runs.append(
                RunRecord(
                    run_id=rid,
                    mode=RunMode.GATED_RSI if memory else RunMode.HARNESS,
                    dataset_split=DatasetSplit.EVOLUTION,
                    model_name="qwen-plus",
                    rsi_version="candidate" if memory else "v0",
                    config_json={
                        "task_ids": list(self.evidence) if rid == CAL else self.anchors,
                        **({"m4_passed": dict(self.baseline)} if rid == CAL else {}),
                        "dispatch": "experiment",
                        "max_steps": 4,
                        "policy_sha256": self.policy,
                        "image_id": IMAGE,
                        "rsi_stage": stage,
                        "bank_digest": digest,
                        "round": i // 2 + 1,
                        "reuse_retrieval": GATE[1] if i == 3 else None,
                    },
                )
            )
        return runs

    def query_batches(self, run: RunRecord) -> dict[str, dict[str, str]]:
        if run.mode != RunMode.GATED_RSI or run.config_json.get("reuse_retrieval"):
            return {}
        ids = run.config_json["task_ids"]
        return {
            f"queries/{run.run_id}/{i // 10}": {
                f"recall/{run.run_id}/{tid}": public_query(self.tasks[tid].instruct_prompt)
                for tid in ids[i : i + 10]
            }
            for i in range(0, len(ids), 10)
        }

    def mandatory(self, stage: str) -> dict[str, float]:
        if stage == "distill":
            required = {
                "judge/" + k: request_cost_bound("qwen-max", e.messages(), JUDGE_OUTPUT)
                for k, e in self.evidence.items()
            }
            for i in range((len(self.evidence) + 9) // 10):
                required[f"bank/{i}"] = retrieval_quote("x" * 3200)
            return required
        required = {}
        for run in self.runs(stage, "preview"):
            for batch, queries in self.query_batches(run).items():
                required[batch] = retrieval_quote("".join(queries.values()))
            for tid in run.config_json["task_ids"]:
                prompt = self.tasks[tid].instruct_prompt
                prefix = f"{run.run_id}/{tid}/0/"
                messages = build_initial_codegen_messages(prompt)
                if run.mode == RunMode.GATED_RSI:
                    messages[-1]["content"] += "x" * MEMORY_BYTES
                    if not run.config_json["reuse_retrieval"]:
                        query = public_query(prompt)
                        required[f"recall/{run.run_id}/{tid}/rerank"] = retrieval_quote(
                            query, ["x" * 320] * 12
                        )
                required[prefix + "generate"] = request_cost_bound("qwen-plus", messages, 2048)
                required[prefix + "self_test"] = request_cost_bound(
                    "qwen-plus", build_selftest_messages(prompt), 2048
                )
        return required

    def config(self) -> dict[str, Any]:
        budgets = {}
        for stage in M5_LIMITS:
            protected = self.mandatory(stage)
            calls, usd = stage_limits(stage)
            amount = round(sum(protected.values()), 6)
            require(len(protected) <= calls and amount <= usd, "Insufficient protected budget")
            budgets[stage] = dict(
                calls=calls, usd=usd, protected_calls=len(protected), protected_usd=amount
            )
        return dict(
            seed=SEED,
            sources=list(self.evidence),
            anchors=self.anchors,
            policy_sha256=self.policy,
            selection="evolution",
            projection_sha256=SHARD_SHA256,
            report_sha256=REPORT_SHA,
            traces_sha256=DB_SHA,
            image_id=IMAGE,
            concurrency=2,
            max_steps=4,
            temperature=0,
            thinking=False,
            fallback=False,
            attempts=1,
            models=["qwen-plus", "qwen-max", "text-embedding-v4", "qwen3-rerank"],
            budgets=budgets,
            min_rerank_score=MIN_RERANK_SCORE,
            domain_policy="zip-required, special-library overlap",
            utility_policy="M4 Harness on the identical injection subset, strict negative lift or zero-zero, n>=5",
            query_batch_size=10,
            carry_to_gate="unused v2 calls only",
            previous_calls=V1_SPENT[0],
            previous_usd=V1_SPENT[1] / 1e6,
            total_calls=620 - V1_SPENT[0],
            total_usd=(1_900_000 - V1_SPENT[1]) / 1e6,
        )


def schedule(runs: list[RunRecord]) -> list[list[tuple[RunRecord, str]]]:
    """Complete one full paired round before the next. Alternate which arm leads each pair."""
    groups = []
    for offset in range(0, len(runs), 2):
        pair = runs[offset : offset + 2]
        groups.append(
            [
                (run, tid)
                for i, tid in enumerate(pair[0].config_json["task_ids"])
                for run in (pair if (i + offset // 2) % 2 == 0 else pair[::-1])
            ]
        )
    return groups
