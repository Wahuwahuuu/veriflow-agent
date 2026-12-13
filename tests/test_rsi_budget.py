"""Meter both retrieval APIs and refuse malformed or ambiguous outcomes."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from veriflow.llm import client
from veriflow.llm.budget import (
    M5_LIMITS,
    BatchBudget,
    BatchBudgetExhausted,
    estimate_cost_usd,
    retrieval_quote,
    stage_limits,
)
from veriflow.runtime import build_runtime


def test_fixed_partition_accounting_and_underfunded_plan(tmp_path):
    assert sum(stage_limits(k)[0] for k in M5_LIMITS) == 422
    assert sum(stage_limits(k)[1] for k in M5_LIMITS) == pytest.approx(1.792986)
    with pytest.raises(BatchBudgetExhausted):
        BatchBudget.for_stage(tmp_path, "gate", {"too_big": 1.01})
    with pytest.raises(BatchBudgetExhausted):
        BatchBudget.for_stage(tmp_path, "distill", {str(i): 0.0001 for i in range(38)})
    assert retrieval_quote("hello" * 100, ["document"] * 12) > retrieval_quote(
        "hello" * 100, ["document"] * 3
    )
    assert estimate_cost_usd("qwen-max", 1000, 1000) == 0.0084
    assert estimate_cost_usd("text-embedding-v4", 1000, 0) == 0.00008
    assert estimate_cost_usd("qwen3-rerank", 1000, 0) == 0.0001
    budget = BatchBudget.for_stage(tmp_path, "calibration", {})
    r = budget.reserve("embed", "text-embedding-v4", 0.001)
    with pytest.raises(RuntimeError):
        budget.settle_input(r, 0)
    with pytest.raises(RuntimeError, match="Unsettled"):
        BatchBudget.for_stage(tmp_path, "calibration", {})
    budget.settle_input(r, 1000)
    assert budget.estimated_usd == 0.00008
    with pytest.raises(RuntimeError):
        budget.settle_input(r, 1000)


@pytest.mark.parametrize(
    "bad", ["short", "duplicate", "empty", "nan", "infinite", "zero", "usage", "ok"]
)
async def test_embedding_validation_and_index_order(bad, monkeypatch):
    sdk = MagicMock()
    monkeypatch.setattr(client, "AsyncOpenAI", sdk)
    embed = client.OpenAIEmbeddingClient(MagicMock(embedding_model="text-embedding-v4"))
    data = [
        SimpleNamespace(index=1, embedding=[1.0] * 1024),
        SimpleNamespace(index=0, embedding=[2.0] * 1024),
    ]
    if bad == "short":
        data[0].embedding.pop()
    if bad == "duplicate":
        data[0].index = 0
    if bad == "empty":
        data.clear()
    if bad in ("nan", "infinite", "zero"):
        data[0].embedding = [
            {"nan": float("nan"), "infinite": float("inf"), "zero": 0.0}[bad]
        ] * 1024
    resp = SimpleNamespace(
        data=data, usage=SimpleNamespace(total_tokens=43) if bad != "usage" else None
    )
    call = sdk.return_value.embeddings.create = AsyncMock(return_value=resp)
    if bad == "ok":
        values, tokens = await embed.embed_with_usage(["x", "y"])
        assert tokens == 43 and values[0][0] == 2.0
        assert call.await_args.kwargs["dimensions"] == 1024
    else:
        with pytest.raises((ValueError, client.UsageUnavailable)):
            await embed.embed_with_usage(["x", "y"])


@pytest.mark.parametrize("style", ["native", "compatible"])
@pytest.mark.parametrize(
    "bad", ["index", "negative", "duplicate", "missing", "score", "usage", "ok"]
)
async def test_rerank_validation(style, bad, monkeypatch):
    resp = MagicMock()
    rows = [dict(index=1, relevance_score=0.2), dict(index=0, relevance_score=0.7)]
    if bad == "index":
        del rows[0]["index"]
    if bad == "negative":
        rows[0]["index"] = -1
    if bad == "duplicate":
        rows[0]["index"] = 0
    if bad == "missing":
        rows.pop()
    if bad == "score":
        rows[0]["relevance_score"] = float("nan")
    data = {"results": rows}
    url = "https://example.invalid/"
    if style == "native":
        data = {"output": data}
        url += "services/rerank/sample"
    if bad != "usage":
        data["usage"] = {"total_tokens": 75}
    resp.json.return_value = data
    mock = MagicMock()
    mock.return_value.__aenter__.return_value.post = AsyncMock(return_value=resp)
    monkeypatch.setattr(client.httpx, "AsyncClient", mock)
    rank = client.HttpRerankClient(MagicMock(rerank_url=url, rerank_model="qwen3-rerank"))
    if bad == "ok":
        result, tokens = await rank.rerank_with_usage("q", ["a", "b"], 2)
        assert result == [(0, 0.7), (1, 0.2)] and tokens == 75
    else:
        with pytest.raises((ValueError, client.UsageUnavailable)):
            await rank.rerank_with_usage("q", ["a", "b"], 2)


async def test_budget_does_not_disable_providers(local_settings, monkeypatch, tmp_path):
    cfg = type(local_settings)
    monkeypatch.setattr(cfg, "resolve_openai_api_key", MagicMock())
    monkeypatch.setattr(cfg, "resolve_rerank_api_key", MagicMock())
    monkeypatch.setattr(cfg, "secret_values_for_redaction", lambda self: [])
    local_settings.rerank_url = "https://example.invalid/"
    sdk = MagicMock()
    sdk.return_value.close = AsyncMock()
    monkeypatch.setattr(client, "AsyncOpenAI", sdk)
    rt = build_runtime(local_settings, batch_budget=BatchBudget.for_stage(tmp_path, "gate", {}))
    assert rt.reranker and rt.embedding and rt.llm
    assert rt.llm._max_attempts == 1 and not rt.llm._allow_fallback
    await rt.close_clients()
    assert sdk.return_value.close.await_count == 2


@pytest.mark.parametrize("model", ["text-embedding-v4", "qwen3-rerank"])
async def test_meter_broken_payload_before_stopping(tmp_path, model):
    from veriflow.llm.budget import InvalidBillablePayload

    budget = BatchBudget.for_stage(tmp_path, "calibration", {})
    broken = AsyncMock(side_effect=InvalidBillablePayload(500))
    with pytest.raises(InvalidBillablePayload):
        await budget.request_input("charge", model, 0.01, broken)
    (charge,) = budget.charges
    assert charge.prompt_tokens == 500 and charge.estimated_cost_usd == estimate_cost_usd(
        model, 500, 0
    )
    with pytest.raises(BatchBudgetExhausted):
        await budget.request_input("next", model, 0.01, broken)
    assert broken.await_count == 1


def test_gate_only_reuses_unspent_v2_requests(tmp_path):
    from veriflow.llm.budget import V1_SPENT, gate_capacity

    assert gate_capacity(tmp_path) == 183
    for stage in ("distill", "calibration"):
        batch = BatchBudget.for_stage(tmp_path, stage, {})
        r = batch.reserve("sample", "text-embedding-v4", 0.01)
        with pytest.raises(BatchBudgetExhausted):
            gate_capacity(tmp_path)
        batch.settle_input(r, 50)
    ledger = BatchBudget.for_stage(tmp_path, "gate", {})
    assert V1_SPENT[0] + 2 + ledger.max_calls == 620
    assert ledger.max_usd == 1.0


def test_prior_ledger_must_match_frozen_hash(tmp_path):
    from veriflow.rsi.artifacts import verify_previous

    (tmp_path / "distill.db").write_bytes(b"modified")
    with pytest.raises(ValueError):
        verify_previous(tmp_path)
    (tmp_path / "gate.db").touch()
    with pytest.raises(ValueError, match="prior run"):
        verify_previous(tmp_path)
