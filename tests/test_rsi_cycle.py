"""Run 33 + 2 x 2 x 16 synthetic tasks through the production ledger and databases."""

from unittest.mock import AsyncMock

import pytest

from tests.test_postgres_store import store  # noqa: F401
from veriflow.llm.budget import BatchBudget, estimate_cost_usd
from veriflow.rsi.cycle import distill, run_cohort
from veriflow.rsi.distiller import Evidence
from veriflow.rsi.plan import GATE, Plan, schedule
from veriflow.runtime import build_runtime
from veriflow.schemas import (
    BenchmarkTask,
    DatasetSplit,
    FailureCategory,
    LLMResponse,
    LLMUsage,
    PatternType,
    SandboxResult,
)


class Controlled:
    def __init__(self):
        self.judgments = self.embeddings = self.queries = self.reranks = self.generations = 0

    async def complete(self, messages, *, model, temperature, enable_thinking, max_tokens):
        assert temperature == 0 and not enable_thinking
        if model == "qwen-max":
            i = self.judgments
            self.judgments += 1
            text = f"Check alignment for variant {chr(97 + i // 26)}{chr(97 + i % 26)}."
        else:
            assert model == "qwen-plus"
            self.generations += 1
            if "black-box unittest" in messages[-1]["content"]:
                assert "untrusted_memory" not in repr(messages)
                text = "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): self.assertTrue(task_func())"
            else:
                text = "def task_func(): return True"
        return LLMResponse(
            content=text,
            model=model,
            usage=LLMUsage(
                prompt_tokens=100,
                completion_tokens=50,
                total_tokens=150,
                estimated_cost_usd=estimate_cost_usd(model, 100, 50),
            ),
        )

    async def embed(self, texts):
        raise AssertionError("Unmetered embedding")

    async def embed_with_usage(self, texts):
        assert len(texts) <= 10
        vectors = []
        for s in texts:
            vector = [0.0] * 1024
            if s.startswith("Check alignment"):
                vector[self.embeddings] = 1.0
                self.embeddings += 1
            else:
                vector[0] = 1.0
                self.queries += 1
            vectors.append(vector)
        return vectors, 10 * len(texts)

    async def rerank(self, *args):
        raise AssertionError("Unmetered reranking")

    async def rerank_with_usage(self, query, docs, n):
        assert len(docs) == n == 12
        self.reranks += 1
        return [(i, 1 - i / 12) for i in range(n)], 120


def fixture_plan():
    tasks = {
        f"fixture/{i}": BenchmarkTask(
            task_id=f"fixture/{i}",
            split=DatasetSplit.EVOLUTION,
            instruct_prompt="Check numpy vector alignment.",
            hidden_test="synthetic suite",
            libs=["numpy"],
        )
        for i in range(49)
    }
    evidence = {
        tid: Evidence(
            tid,
            ["numpy"],
            FailureCategory.NONE,
            PatternType.POSITIVE,
            "Review alignment.",
            "Inspect alignment.",
            (),
        )
        for tid in list(tasks)[:33]
    }
    return Plan(tasks, evidence, list(tasks)[33:], "fixture", dict.fromkeys(evidence, True))


def test_interleaving_and_protected_minima():
    plan = fixture_plan()
    assert [r["protected_calls"] for r in plan.config()["budgets"].values()] == [37, 103, 146]
    first, second = schedule(plan.runs("gate", "digest"))
    assert len(first) == len(second) == 32
    for i, tid in enumerate(plan.anchors):
        for j, group in enumerate((first, second)):
            pair = group[i * 2 : i * 2 + 2]
            assert [k for _, k in pair] == [tid, tid]
            assert [r.run_id for r, _ in pair] == list(GATE[j * 2 : j * 2 + 2])[
                :: 1 if (i + j) % 2 == 0 else -1
            ]


async def test_complete_cycle_no_replay_or_blind_access(store, local_settings, tmp_path):  # noqa: F811
    await exercise_cycle(store, local_settings, tmp_path, 3)


async def test_no_matches_replay_empty_snapshots_without_rebilling(local_settings, tmp_path):
    from veriflow.store.sqlite_store import SQLiteStateStore

    db = SQLiteStateStore(tmp_path / "blank.db")
    await db.init()
    try:
        await exercise_cycle(db, local_settings, tmp_path, 0)
    finally:
        await db.close()


async def exercise_cycle(db, local_settings, tmp_path, width):
    plan = fixture_plan()
    mock = Controlled()
    if not width:

        async def low_scores(query, docs, n):
            mock.reranks += 1
            return [(i, 0.01) for i in range(n)], 120

        mock.rerank_with_usage = low_scores

    def ledger(stage):
        return BatchBudget.for_stage(tmp_path, stage, plan.mandatory(stage))

    report = await distill(plan, db, mock, mock, ledger("distill"), tmp_path)
    assert report["accepted"] == report["naive"] == mock.embeddings == mock.judgments == 33
    assert report["ledger"]["calls"] == 37
    sandbox = AsyncMock()
    sandbox.execute.return_value = SandboxResult(exit_code=0, passed=True)
    cfg = local_settings.model_copy(
        update={"openai_model": "qwen-plus", "reasoning_model": "qwen-plus"}
    )
    for stage, calls in (("calibration", 103), ("gate", 146)):
        batch = ledger(stage)
        rt = build_runtime(
            cfg,
            llm_override=mock,
            store_override=db,
            sandbox_override=sandbox,
            batch_budget=batch,
        )
        rt.retriever._embedding = rt.retriever._reranker = mock
        original = report["digest"]
        report = await run_cohort(plan, rt, stage, batch, original, tmp_path)
        assert report["ledger"]["calls"] == calls
        assert all(len(s) == width for runs in report["selections"].values() for s in runs.values())
        assert rt.catalog.verified_suites == 0
        if stage == "calibration":
            assert sum(r["count"] for r in report["utility"]) == 33 * width
            if not width:
                assert all(
                    r["score"] is r["baseline_rate_on_injected"] is r["lift"] is None
                    for r in report["utility"]
                )
            assert all(r["active"] for r in report["utility"])
            assert await db.apply_calibration(report["arms"][0]["run_id"]) == 0
            assert await run_cohort(plan, rt, stage, batch, original, tmp_path) == report
    assert mock.queries == mock.reranks == 49
    assert mock.generations == sandbox.execute.await_count == 194
    assert report["selections"][GATE[1]] == report["selections"][GATE[3]]
    assert not report["verdict"]["approved"] and report["verdict"]["net_gain"] == 0
    assert report["comparison"]["aa_rate"] == report["comparison"]["bb_rate"] == 0
    assert await rt.eval_runner.execute_one(run_id=GATE[3], task=plan.tasks[plan.anchors[0]])
    assert mock.queries == 49 and mock.generations == 194
    with pytest.raises(ValueError, match="unavailable"):
        await db.hybrid_recall(
            query="numpy", lib_tags=[], vector=None, version_tag="candidate", exclude_source="x"
        )


def test_m2_and_m5_inputs_never_decode_unapproved_manifest_sections(monkeypatch):
    from scripts import smoke_evolution

    from veriflow.eval import catalog

    class PrefixOnly:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read(self, size):
            assert size == 8247
            return b"invalid prefix"

    class FakePath:
        def is_symlink(self):
            return False

        def is_file(self):
            return True

        def open(self, mode, *, buffering):
            assert mode == "rb" and buffering == 0
            return PrefixOnly()

    monkeypatch.setattr(catalog, "MANIFEST", FakePath())
    for read in (
        smoke_evolution.selection,
        lambda: catalog.TaskCatalog(cycle=True).select(DatasetSplit.EVOLUTION),
    ):
        with pytest.raises(ValueError, match="prefix"):
            read()


async def test_unsafe_judgment_retains_reason_without_payload(tmp_path):
    from veriflow.store.sqlite_store import SQLiteStateStore

    class Mixed(Controlled):
        async def complete(self, *args, **kwargs):
            reply = await super().complete(*args, **kwargs)
            choices = {
                1: "ABSTAIN",
                2: "assertCanaryDoNotStore",
                3: "Keep arrays aligned.",
                4: "Keep arrays aligned.",
            }
            return reply.model_copy(update={"content": choices.get(self.judgments, reply.content)})

    mock = Mixed()
    db = SQLiteStateStore(tmp_path / "safety.db")
    await db.init()
    try:
        plan = fixture_plan()
        budget = BatchBudget.for_stage(tmp_path, "distill", plan.mandatory("distill"))
        report = await distill(plan, db, mock, mock, budget, tmp_path)
        decisions = list(report["decisions"].values())
        assert decisions[0]["status"] == "abstained"
        assert decisions[1]["reason"] == "private_test" and decisions[1]["status"] == "rejected"
        assert decisions[3]["reason"] == "duplicate"
        assert report["ledger"]["calls"] == 36
        assert "CanaryDoNotStore" not in repr(report)
        for item in tmp_path.rglob("*.json"):
            assert b"CanaryDoNotStore" not in item.read_bytes()
    finally:
        await db.close()
