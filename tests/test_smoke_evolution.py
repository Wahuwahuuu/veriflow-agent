"""Exercise both M2 phases, persisted budget and rendered UI without Docker, data or a provider."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from unittest.mock import AsyncMock

import pytest
from scripts import smoke_evolution as smoke

from veriflow.llm.budget import BatchBudgetExhausted
from veriflow.schemas import (
    BenchmarkTask,
    DatasetSplit,
    FailureCategory,
    LLMResponse,
    LLMUsage,
    SandboxResult,
)


def test_frozen_selection_is_exact():
    assert list(smoke.selection()) == [
        f"BigCodeBench/{i}" for i in (1137, 528, 89, 477, 879, 123, 1006, 990, 928, 273)
    ]


async def test_preflight_gate_hard_call_cap_and_replay(tmp_path, monkeypatch):
    monkeypatch.setattr(smoke, "OUT", tmp_path)
    with pytest.raises(RuntimeError, match="Preflight required"):
        await smoke.run_stage("remaining")

    specs = {tid: "Public spec" for tid in smoke.selection()}

    class Catalog:
        def select(self, split, ids):
            assert split == DatasetSplit.EVOLUTION
            return [
                BenchmarkTask(task_id=tid, split=split, instruct_prompt=specs[tid], hidden_test="")
                for tid in ids
            ]

        def suite_ref(self, task):
            path = tmp_path / "fixture"
            path.write_bytes(b"private_marker")
            return path, hashlib.sha256(b"private_marker").hexdigest()

    model = AsyncMock()
    suite_code = "import unittest\nclass T(unittest.TestCase):\n    def test_public(self): self.assertEqual(task_func(), 1)\n"

    async def complete(messages, **kw):
        assert "private_marker" not in repr(messages)
        assert not kw["enable_thinking"]
        assert kw["max_tokens"] == 2048
        assert kw["model"] == "qwen-plus"
        suite = "black-box unittest" in messages[-1]["content"]
        if "Current Implementation" in messages[-1]["content"]:
            assert suite_code in messages[-1]["content"]
        return LLMResponse(
            content=suite_code if suite else f"candidate = {model.complete.await_count}",
            model=kw["model"],
            usage=LLMUsage(
                prompt_tokens=100, completion_tokens=50, total_tokens=150, estimated_cost_usd=0.0001
            ),
        )

    model.complete.side_effect = complete

    def client(settings, **kw):
        assert kw == {"max_retries": 1, "allow_fallback": False}
        return model

    sandbox = AsyncMock()
    sandbox.remaining.return_value = 0

    async def execute(code, suite):
        if suite == "private_marker":
            return SandboxResult(exit_code=0, passed=True)
        return SandboxResult(
            exit_code=1,
            passed=False,
            error_category=FailureCategory.TYPE_OR_VALUE,
            stderr=f"ValueError: synthetic {sandbox.execute.await_count}",
        )

    sandbox.execute.side_effect = execute
    monkeypatch.setattr(smoke, "TaskCatalog", Catalog)
    monkeypatch.setattr(smoke, "OpenAICompatibleLLMClient", client)
    monkeypatch.setattr(smoke, "DockerSandboxPool", lambda settings, **kw: sandbox)
    await smoke.run_stage("preflight")
    assert model.complete.await_count == 12
    report = json.loads((tmp_path / "preflight.json").read_bytes())
    assert all(run["ui_verified"] for run in report["runs"])
    assert report["runs"][1]["valid_suites"] == 2
    assert report["runs"][1]["top_level_defs"] == 0
    assert "private_marker" not in str(report)
    assert all(t["passed"] for r in report["runs"] for t in r["tasks"])
    for _ in range(2):
        # Six protected requests remain. A global stop must never score a partial task.
        with pytest.raises(BatchBudgetExhausted, match="batch_calls"):
            await smoke.run_stage("remaining")
        assert model.complete.await_count == 44
        with sqlite3.connect(tmp_path / "traces.db") as db:
            assert db.execute(
                "SELECT count(*) FROM tasks WHERE status='RUNNING' AND final_passed IS NULL"
            ).fetchone() == (1,)
            assert db.execute("SELECT count(*) FROM tasks WHERE status='FAILED'").fetchone() == (0,)
        assert not (tmp_path / "remaining.json").exists()
