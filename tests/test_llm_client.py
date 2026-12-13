"""SDK-free transport doubles for retries, real usage accounting and batch limits."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from openai import APIStatusError

from veriflow.llm import client
from veriflow.llm.budget import BatchBudget, BudgetExceeded, estimate_cost_usd
from veriflow.schemas import LLMResponse, LLMUsage


@pytest.fixture
def transport(monkeypatch):
    sdk = MagicMock()
    monkeypatch.setattr(client, "AsyncOpenAI", sdk)
    monkeypatch.setattr(client.asyncio, "sleep", AsyncMock())
    settings = MagicMock(openai_model="qwen-plus", fast_model="qwen-flash")
    return sdk, settings


def error(status):
    return APIStatusError(
        "synthetic",
        response=httpx.Response(status, request=httpx.Request("POST", "https://example.invalid")),
        body=None,
    )


def test_sdk_retries_disabled(transport):
    sdk, settings = transport
    client.OpenAICompatibleLLMClient(settings)
    client.OpenAIEmbeddingClient(settings)
    assert len(sdk.call_args_list) == 2
    assert all(call.kwargs["max_retries"] == 0 for call in sdk.call_args_list)


@pytest.mark.parametrize("fallback", [True, False])
async def test_single_application_attempt_limit(transport, fallback):
    _, settings = transport
    llm = client.OpenAICompatibleLLMClient(settings, allow_fallback=fallback, max_retries=3)
    llm._stream_once = AsyncMock(side_effect=[error(429), error(503), error(503)])
    with pytest.raises(APIStatusError):
        await llm.complete([], enable_thinking=True)
    calls = llm._stream_once.await_args_list
    assert [c.kwargs["model"] for c in calls] == ["qwen-plus"] * 2 + [
        "qwen-flash" if fallback else "qwen-plus"
    ]
    assert calls[-1].kwargs["enable_thinking"] is not fallback
    assert client.asyncio.sleep.await_count == 2


async def test_permanent_error_never_falls_back(transport):
    _, settings = transport
    llm = client.OpenAICompatibleLLMClient(settings)
    llm._stream_once = AsyncMock(side_effect=error(401))
    with pytest.raises(APIStatusError):
        await llm.complete([])
    assert llm._stream_once.await_count == 1
    client.asyncio.sleep.assert_not_awaited()


@pytest.mark.parametrize(
    "usage",
    [
        None,
        SimpleNamespace(prompt_tokens=197),
        SimpleNamespace(prompt_tokens=197, completion_tokens=31),
    ],
)
async def test_stream_closes_and_never_guesses_missing_usage(transport, usage):
    sdk, settings = transport
    stream = MagicMock()
    stream.__aenter__.return_value = stream
    stream.__aiter__.return_value = [
        SimpleNamespace(
            choices=[SimpleNamespace(delta=SimpleNamespace(content="answer"))], usage=None
        ),
        SimpleNamespace(choices=[], usage=usage),
    ]
    sdk.return_value.chat.completions.create = AsyncMock(return_value=stream)
    llm = client.OpenAICompatibleLLMClient(settings)
    if getattr(usage, "completion_tokens", None) is None:
        with pytest.raises(client.UsageUnavailable):
            await llm.complete([])
    else:
        reply = await llm.complete([])
        assert reply.usage.total_tokens == 228
        assert reply.usage.estimated_cost_usd == estimate_cost_usd("qwen-plus", 197, 31)
    stream.__aexit__.assert_awaited_once()
    sdk.return_value.chat.completions.create.assert_awaited_once()


def response():
    return LLMResponse(
        content="private_content_marker",
        model="qwen-plus",
        usage=LLMUsage(
            prompt_tokens=100, completion_tokens=50, total_tokens=150, estimated_cost_usd=0.0001
        ),
    )


def test_batch_guard_protects_mandatory_calls_across_processes(tmp_path):
    path = tmp_path / "budget.json"
    settings = dict(max_calls=2, max_usd=0.50, mandatory={"base": 0.002})
    budget = BatchBudget(path, **settings)
    charge = budget.reserve("repair", "qwen-plus", 0.03)
    with pytest.raises(RuntimeError, match="Unsettled"):
        BatchBudget(path, **settings)
    budget.settle(charge, response())
    resumed = BatchBudget(path, **settings)
    assert resumed.estimated_usd == 0.0001
    assert "private_content_marker" not in path.read_text()
    with pytest.raises(RuntimeError, match="already billed"):
        resumed.reserve("repair", "qwen-plus", 0.03)
    with pytest.raises(BudgetExceeded, match="batch_calls"):
        resumed.reserve("optional", "qwen-plus", 0.03)
    resumed.settle(resumed.reserve("base", "qwen-plus", 0.002), response())
    assert resumed.estimated_usd == 0.0002 and len(resumed.charges) == 2


def test_cost_limit_includes_reservations_and_protected_future_calls(tmp_path):
    b = BatchBudget(tmp_path / "cost.json", max_calls=50, max_usd=0.50, mandatory={"base": 0.01})
    with pytest.raises(BudgetExceeded, match="batch_cost"):
        b.reserve("repair", "qwen-plus", 0.490001)
    b.reserve("repair", "qwen-plus", 0.49)
    b.reserve("base", "qwen-plus", 0.01)
    assert b.estimated_usd == 0.5
    with pytest.raises(BudgetExceeded, match="batch_cost"):
        b.reserve("more", "qwen-plus", 0.0001)
