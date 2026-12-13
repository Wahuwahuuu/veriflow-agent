"""Isolated mock projection and transactional two-stage replay. No external services."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
from unittest.mock import AsyncMock

import httpx
import pytest
from scripts import prepare_evolution
from scripts import run_ablation as ab

from veriflow.api.app import create_app
from veriflow.eval import catalog
from veriflow.eval.blind_verify import blind_verify
from veriflow.llm.budget import BatchBudgetExhausted
from veriflow.runtime import build_runtime
from veriflow.schemas import (
    DatasetSplit,
    FailureCategory,
    LLMResponse,
    LLMUsage,
    SandboxResult,
)
from veriflow.worker.main import run_worker_loop

IDS = [f"BigCodeBench/{100000 + i}" for i in range(5)]
SECRET = "blind_suite_canary_824"
PUBLIC_TEST = """import unittest
class T(unittest.TestCase):
    def test_public(self):
        self.assertEqual(task_func(),2)
"""


def digest(data):
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def shard(tmp_path, monkeypatch):
    root = tmp_path / "projection"
    private = root / "private"
    private.mkdir(parents=True)
    marker = digest(SECRET.encode())
    (private / marker).write_text(SECRET)
    specs = {
        i: {
            "instruct_prompt": "Implement task_func for " + i,
            "entry_point": "task_func",
            "suite_sha256": marker,
        }
        for i in IDS
    }
    data = json.dumps(specs).encode()
    (root / "public.json").write_bytes(data)
    for module in (catalog, ab):
        monkeypatch.setattr(module, "SHARD_SHA256", digest(data))
        monkeypatch.setattr(module, "SIZE", len(IDS))
        monkeypatch.setattr(module, "evolution_ids", lambda: dict.fromkeys(IDS, ["csv"]))
    monkeypatch.setattr(ab, "TaskCatalog", lambda: catalog.TaskCatalog(root))
    return root


def test_offline_catalog_denies_unavailable_or_mixed_selections(tmp_path, shard):
    smoke = catalog.TaskCatalog(tmp_path / "missing")
    assert len(smoke.select(DatasetSplit.SMOKE)) == 3
    with pytest.raises(ValueError, match="sealed"):
        smoke.select(DatasetSplit.HELD_OUT)
    real = catalog.TaskCatalog(shard)
    for ids in ([], [IDS[0]] * 2, [IDS[0], "smoke/json_flatten"], [IDS[0], "unknown"]):
        with pytest.raises(ValueError):
            real.select(DatasetSplit.EVOLUTION, ids)
    tasks = real.select(DatasetSplit.EVOLUTION, limit=2)
    assert [t.task_id for t in tasks] == IDS[:2]
    tasks[0].instruct_prompt = "altered"
    with pytest.raises(ValueError, match="Unverified"):
        real.suite_ref(tasks[0])
    (shard / "public.json").write_bytes(b"{}")
    with pytest.raises(ValueError, match="digest"):
        catalog.TaskCatalog(shard).select(DatasetSplit.EVOLUTION)
    with pytest.raises(ValueError, match="checksum"):
        prepare_evolution.prepare(b"invalid", tmp_path / "noop")


async def test_private_payload_opened_only_at_verification(shard, monkeypatch):
    store = catalog.TaskCatalog(shard)
    opened = []
    verify = catalog.verified_bytes

    def observe(path, digest):
        opened.append(path.parent.name)
        return verify(path, digest)

    monkeypatch.setattr(catalog, "verified_bytes", observe)
    t = store.select(DatasetSplit.EVOLUTION)[0]
    assert "private" not in opened and SECRET not in repr(t) and t.canonical_solution == ""
    sandbox = AsyncMock()
    sandbox.execute.return_value = SandboxResult(exit_code=0, passed=True)
    assert (await blind_verify(t, "public", sandbox, catalog=store)).passed
    sandbox.execute.assert_awaited_once_with("public", SECRET)
    assert opened.count("private") == 1
    next((shard / "private").iterdir()).write_bytes(b"tampered")
    with pytest.raises(ValueError, match="digest"):
        await blind_verify(t, "public", sandbox, catalog=store)
    assert sandbox.execute.await_count == 1


class FakeModel:
    def __init__(self):
        self.calls = []
        self.active = self.peak = 0

    async def complete(self, messages, **kw):
        assert SECRET not in repr(messages)
        assert kw == dict(
            model="qwen-plus", temperature=0.0, max_tokens=2048, enable_thinking=False
        )
        self.calls.append(kw)
        self.active += 1
        self.peak = max(self.peak, self.active)
        await asyncio.sleep(0.005)
        self.active -= 1
        content = "def task_func(): return 1"
        if "black-box unittest" in messages[-1]["content"]:
            content = PUBLIC_TEST
        elif "Current Implementation" in messages[-1]["content"]:
            content = "def task_func(): return 2"
        return LLMResponse(
            content=content,
            model="qwen-plus",
            usage=LLMUsage(
                prompt_tokens=100, completion_tokens=50, total_tokens=150, estimated_cost_usd=0.0001
            ),
        )

    async def aclose(self):
        pass


@pytest.fixture
def experiment(tmp_path, monkeypatch, shard):
    model = FakeModel()

    def provider(settings, **kw):
        assert not kw["allow_fallback"] and kw["max_retries"] == 1
        assert (
            settings.effective_store_backend == "sqlite"
            and settings.effective_queue_backend == "memory"
        )
        return model

    pool = AsyncMock()
    pool.remaining.return_value = 0

    async def execute(code, suite):
        passed = code.rstrip().endswith("return 2")
        return SandboxResult(
            exit_code=0 if passed else 1,
            passed=passed,
            error_category=FailureCategory.NONE if passed else FailureCategory.ASSERTION,
            stderr=""
            if passed
            else ("AssertionError: " + SECRET if suite == SECRET else "AssertionError: 1 != 2"),
        )

    pool.execute.side_effect = execute
    monkeypatch.setattr(ab, "image_id", AsyncMock(return_value="test-image"))
    monkeypatch.setattr(ab, "OUT", tmp_path)
    monkeypatch.setattr(ab, "OpenAICompatibleLLMClient", provider)
    monkeypatch.setattr(ab, "DockerSandboxPool", lambda *a, **kw: pool)
    return model, pool


async def test_pilot_resume_loopback_and_export(experiment, tmp_path):
    model, pool = experiment
    with pytest.raises(RuntimeError, match="Preflight"):
        await ab.run_stage("unit", "remaining", 2)
    with pytest.raises(ValueError):
        await ab.run_stage("../unit", "preflight", 2)
    await ab.run_stage("unit", "preflight", 2)
    root = tmp_path / "unit"
    assert len(model.calls) == 8 and model.peak == 2
    for stage in ("preflight", "report"):
        await ab.run_stage("unit", stage, 2)
    assert len(model.calls) == 8
    with pytest.raises(RuntimeError, match="configuration"):
        await ab.run_stage("unit", "remaining", 3)
    assert len(model.calls) == 8
    await ab.run_stage("unit", "remaining", 2)
    await ab.run_stage("unit", "remaining", 2)
    assert len(model.calls) == 4 * len(IDS)
    assert pool.execute.await_count == 4 * len(IDS)
    report = json.loads((root / "report.json").read_bytes())
    assert report["pairs"]["gains"] == IDS and not report["pairs"]["regressions"]
    assert report["ui_verified"] and report["leaks"] == 0
    assert report["arms"]["harness"]["metrics"]["avg_repairs"] == 1
    assert report["arms"]["harness"]["metrics"]["compression"]["sent_to_repair"]["count"] == 5
    assert all(a["status"] == "completed" for a in report["arms"].values())
    for path in (root / "report.md", root / "report.json", root / "budget.db", root / "traces.db"):
        assert SECRET.encode() not in path.read_bytes()
    with sqlite3.connect(root / "budget.db") as db:
        db.execute("UPDATE charges SET prompt_tokens=42 WHERE rowid=1")
    with pytest.raises(RuntimeError, match="settlement"):
        await ab.run_stage("unit", "remaining", 2)
    assert len(model.calls) == 4 * len(IDS)


async def test_batch_halt_never_scores_a_partial_task(experiment, tmp_path, monkeypatch):
    model, pool = experiment
    monkeypatch.setattr(ab, "MAX_CALLS", 1)
    with pytest.raises(BatchBudgetExhausted):
        await ab.run_stage("stop", "preflight", 2)
    assert not model.calls and not pool.execute.await_count
    with sqlite3.connect(tmp_path / "stop" / "traces.db") as db:
        assert db.execute("SELECT DISTINCT status FROM runs").fetchall() == [("paused",)]
        assert db.execute("SELECT DISTINCT status,final_passed FROM tasks").fetchall() == [
            ("RUNNING", None)
        ]
        assert db.execute("SELECT count(*) FROM step_traces").fetchone() == (0,)
    assert not (tmp_path / "stop" / "preflight.json").exists()


async def test_api_inline_and_worker_share_selection_and_replay(shard, local_settings, experiment):
    model, pool = experiment
    rt = build_runtime(
        local_settings,
        catalog=catalog.TaskCatalog(shard),
        sandbox_override=pool,
        llm_override=model,
    )
    rt.retriever.retrieve = AsyncMock(side_effect=AssertionError("RSI disabled"))
    app = create_app(runtime=rt)
    base = {"mode": "zero_shot", "dataset_split": "evolution", "task_ids": IDS[:1]}
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
    ):
        for patch in (
            {"dataset_split": "held_out"},
            {"mode": "gated_rsi"},
            {"task_ids": []},
            {"task_ids": IDS[:1] + ["unknown"]},
            {"dataset_split": "smoke"},
        ):
            assert (await client.post("/api/v1/runs", json=base | patch)).status_code == 400
        assert not model.calls and not await rt.store.list_runs()
        inline = (await client.post("/api/v1/runs", json=base)).raise_for_status().json()
        queued = (
            (await client.post("/api/v1/runs", json=base | {"execute_inline": False}))
            .raise_for_status()
            .json()
        )
        assert len(model.calls) == 1
        assert SECRET not in (await client.get("/api/v1/runs/" + inline["run_id"] + "/traces")).text
    assert await run_worker_loop(rt, max_jobs=1) == 1
    async with app.router.lifespan_context(app):
        for row in (inline, queued):
            assert (await rt.store.get_run(row["run_id"])).status == "completed"
            task = rt.catalog.select(DatasetSplit.EVOLUTION, IDS[:1])[0]
            await rt.eval_runner.execute_one(run_id=row["run_id"], task=task)
            task.instruct_prompt = "changed"
            with pytest.raises(ValueError, match="catalog"):
                await rt.eval_runner.execute_one(run_id=row["run_id"], task=task)
    assert len(model.calls) == 2
    rt.retriever.retrieve.assert_not_awaited()


def test_pinned_parquet_projection_keeps_only_authorized_columns_and_ids(tmp_path, monkeypatch):
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")

    def data(ids):
        table = pa.table(
            {
                "task_id": ids,
                "entry_point": ["task_func"] * len(ids),
                "instruct_prompt": ["public_" + tid for tid in ids],
                "test": ["fixture_" + tid for tid in ids],
                "canonical_solution": ["reference_sentinel"] * len(ids),
            }
        )
        sink = pa.BufferOutputStream()
        pq.write_table(table, sink)
        result = sink.getvalue().to_pybytes()
        monkeypatch.setattr(prepare_evolution, "PARQUET_SHA256", digest(result))
        return result

    monkeypatch.setattr(prepare_evolution, "evolution_ids", lambda: {"allowed": []})
    expected = {
        "allowed": {
            "instruct_prompt": "public_allowed",
            "entry_point": "task_func",
            "suite_sha256": digest(b"fixture_allowed"),
        }
    }
    expected_hash = digest(json.dumps(expected, sort_keys=True, separators=(",", ":")).encode())
    monkeypatch.setattr(prepare_evolution, "SHARD_SHA256", expected_hash)
    target = tmp_path / "filtered"
    for labels in (["other"], ["allowed", "allowed"]):
        with pytest.raises(ValueError, match="projection"):
            prepare_evolution.prepare(data(labels), target)
        assert not target.exists()
    assert prepare_evolution.prepare(data(["other", "allowed"]), target) == expected_hash
    assert json.loads((target / "public.json").read_bytes()) == expected
    assert [p.name for p in (target / "private").iterdir()] == [digest(b"fixture_allowed")]


async def test_pause_between_failed_public_check_and_repair_resumes_only_missing_calls(
    tmp_path, experiment, monkeypatch
):
    model, _ = experiment
    reserve = ab.BatchBudget.reserve

    def interrupt(self, key, model, estimated_usd):
        if key.endswith("/1/repair"):
            raise BatchBudgetExhausted("batch_cost")
        return reserve(self, key, model, estimated_usd)

    with monkeypatch.context() as patch:
        patch.setattr(ab.BatchBudget, "reserve", interrupt)
        with pytest.raises(BatchBudgetExhausted, match="batch_cost"):
            await ab.run_stage("resume", "preflight", 2)
    with sqlite3.connect(tmp_path / "resume" / "traces.db") as db:
        assert (
            db.execute("""SELECT COUNT(*) FROM step_traces s
        JOIN tasks t USING(run_id,task_id) WHERE s.phase='self_test' AND s.step_idx=1
        AND t.status='RUNNING' AND t.final_passed IS NULL AND t.circuit_reason IS NULL""").fetchone()[
                0
            ]
            >= 1
        )
    count = len(model.calls)
    assert 0 < count < 8
    await ab.run_stage("resume", "preflight", 2)
    report = json.loads((tmp_path / "resume" / "preflight.json").read_bytes())
    assert report["calls"] == len(model.calls) == 8
    assert report["arms"]["harness"]["metrics"]["passed"] == 2
