"""Shared pytest fixtures for VeriFlow Agent."""

from __future__ import annotations

from pathlib import Path

import pytest

from veriflow.config import Settings
from veriflow.schemas import LLMResponse, LLMUsage

pytest_plugins = ["tests.middleware"]


class ScriptedLLMProvider:
    """Deterministic fake LLM provider returning queued replies and recording calls."""

    def __init__(self, replies: list[str]):
        self._replies = list(replies)
        self.calls: list[dict[str, object]] = []

    async def complete(
        self,
        messages: list[dict[str, str]],
        *,
        model: str | None = None,
        temperature: float = 0.0,
        max_tokens: int = 2048,
        enable_thinking: bool = False,
    ) -> LLMResponse:
        self.calls.append(
            {"messages": messages, "model": model, "enable_thinking": enable_thinking}
        )
        text = (
            self._replies.pop(0)
            if self._replies
            else "```python\ndef task_func():\n    return None\n```"
        )
        return LLMResponse(
            content=text,
            model=model or "fake-qwen-plus",
            usage=LLMUsage(
                prompt_tokens=100,
                completion_tokens=50,
                total_tokens=150,
                estimated_cost_usd=0.0001,
            ),
            latency_ms=12.5,
            ttft_ms=4.2,
        )


@pytest.fixture
def local_settings(tmp_path: Path) -> Settings:
    return Settings(
        _env_file=None,  # type: ignore[call-arg]
        veriflow_mode="local",
        veriflow_sqlite_path=tmp_path / "test_veriflow.db",
        veriflow_max_steps=4,
        veriflow_max_tokens_per_task=10_000,
        veriflow_max_cost_usd_per_task=0.10,
    )
