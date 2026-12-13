"""Async OpenAI-compatible LLM, Embedding, and Rerank clients.

Features:
- Streams chat completions to capture true TTFT (Time-to-First-Token).
- Supports Qwen `enable_thinking` toggle via `extra_body`.
- Exponential backoff with jitter + automatic fallback to `FAST_MODEL`.
- Strict credential hygiene: reads `SecretStr`, never logs keys or Authorization headers.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from typing import Any, cast

import httpx
from openai import APIConnectionError, APIStatusError, APITimeoutError, AsyncOpenAI, RateLimitError

from veriflow.config import Settings
from veriflow.observability.metrics import LLM_REQUESTS_TOTAL, LLM_TOKENS_TOTAL, LLM_TTFT_SECONDS
from veriflow.schemas import LLMResponse, LLMUsage

logger = logging.getLogger("veriflow.llm")

# Approximate per-1K token USD pricing for budget guards (override via calibration in prod)
_MODEL_PRICE_PER_1K: dict[str, tuple[float, float]] = {
    "qwen-plus": (0.0004, 0.0012),
    "qwen-flash": (0.0001, 0.0003),
    "qwen-max": (0.0020, 0.0060),
}


def estimate_cost_usd(model: str, prompt_tokens: int, completion_tokens: int) -> float:
    in_price, out_price = _MODEL_PRICE_PER_1K.get(model, (0.0005, 0.0015))
    return round((prompt_tokens / 1000.0) * in_price + (completion_tokens / 1000.0) * out_price, 6)


class OpenAICompatibleLLMClient:
    """Primary async LLM client supporting DashScope/OpenAI-compatible endpoints."""

    def __init__(self, settings: Settings, *, max_retries: int = 3, timeout_sec: float = 60.0):
        self._settings = settings
        self._max_retries = max_retries
        api_key = settings.resolve_openai_api_key()
        if api_key is None:
            raise RuntimeError(
                "No OPENAI_API_KEY or DASHSCOPE_API_KEY configured. "
                "Run with `scripts/with_env.sh` or set `.env.local`."
            )
        self._client = AsyncOpenAI(
            api_key=api_key.get_secret_value(),
            base_url=settings.openai_base_url,
            timeout=timeout_sec,
        )

    async def complete(
        self,
        messages: list[dict[str, str]],
        *,
        model: str | None = None,
        temperature: float = 0.0,
        max_tokens: int = 2048,
        enable_thinking: bool = False,
    ) -> LLMResponse:
        primary_model = model or self._settings.openai_model
        fallback_model = self._settings.fast_model
        models_to_try = [primary_model]
        if fallback_model and fallback_model != primary_model:
            models_to_try.append(fallback_model)

        last_err: Exception | None = None
        for idx, candidate_model in enumerate(models_to_try):
            used_fallback = idx > 0
            for attempt in range(self._max_retries):
                try:
                    return await self._stream_once(
                        messages=messages,
                        model=candidate_model,
                        temperature=temperature,
                        max_tokens=max_tokens,
                        enable_thinking=enable_thinking and not used_fallback,
                        used_fallback=used_fallback,
                    )
                except (RateLimitError, APITimeoutError, APIConnectionError, APIStatusError) as exc:
                    status_code = getattr(exc, "status_code", None)
                    retryable = isinstance(
                        exc, (RateLimitError, APITimeoutError, APIConnectionError)
                    ) or (status_code is not None and status_code >= 500)
                    last_err = exc
                    LLM_REQUESTS_TOTAL.labels(
                        model=candidate_model, status="error", fallback=str(used_fallback)
                    ).inc()
                    if not retryable:
                        break
                    backoff = min(8.0, (0.5 * (2**attempt)) + random.uniform(0.05, 0.25))
                    logger.warning(
                        "LLM call transient error; retrying",
                        extra={
                            "extra_fields": {
                                "model": candidate_model,
                                "attempt": attempt + 1,
                                "backoff_sec": round(backoff, 2),
                                "error_type": type(exc).__name__,
                            }
                        },
                    )
                    await asyncio.sleep(backoff)

        assert last_err is not None
        raise last_err

    async def _stream_once(
        self,
        *,
        messages: list[dict[str, str]],
        model: str,
        temperature: float,
        max_tokens: int,
        enable_thinking: bool,
        used_fallback: bool,
    ) -> LLMResponse:
        t0 = time.perf_counter()
        ttft_ms = 0.0
        chunks: list[str] = []
        prompt_tokens = 0
        completion_tokens = 0

        extra_body: dict[str, Any] = {"enable_thinking": enable_thinking}
        stream = await self._client.chat.completions.create(
            model=model,
            messages=cast(Any, messages),
            temperature=temperature,
            max_tokens=max_tokens,
            stream=True,
            stream_options={"include_usage": True},
            extra_body=extra_body,
        )

        async for chunk in stream:
            if chunk.choices:
                delta = chunk.choices[0].delta
                if delta and delta.content:
                    if ttft_ms == 0.0:
                        ttft_ms = (time.perf_counter() - t0) * 1000.0
                    chunks.append(delta.content)
            usage = getattr(chunk, "usage", None)
            if usage is not None:
                prompt_tokens = int(usage.prompt_tokens or 0)
                completion_tokens = int(usage.completion_tokens or 0)

        latency_ms = (time.perf_counter() - t0) * 1000.0
        if ttft_ms == 0.0:
            ttft_ms = latency_ms

        content = "".join(chunks)
        if prompt_tokens == 0 and completion_tokens == 0:
            # Conservative char-based fallback if upstream omits stream usage
            prompt_tokens = max(1, sum(len(m.get("content", "")) for m in messages) // 4)
            completion_tokens = max(1, len(content) // 4)

        total_tokens = prompt_tokens + completion_tokens
        cost = estimate_cost_usd(model, prompt_tokens, completion_tokens)

        LLM_REQUESTS_TOTAL.labels(
            model=model, status="ok", fallback=str(used_fallback)
        ).inc()
        LLM_TTFT_SECONDS.labels(model=model).observe(ttft_ms / 1000.0)
        LLM_TOKENS_TOTAL.labels(model=model, kind="prompt").inc(prompt_tokens)
        LLM_TOKENS_TOTAL.labels(model=model, kind="completion").inc(completion_tokens)

        return LLMResponse(
            content=content,
            model=model,
            usage=LLMUsage(
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=total_tokens,
                estimated_cost_usd=cost,
            ),
            latency_ms=round(latency_ms, 2),
            ttft_ms=round(ttft_ms, 2),
            used_fallback=used_fallback,
            thinking_enabled=enable_thinking,
        )


class OpenAIEmbeddingClient:
    """Async embedding client using `EMBEDDING_MODEL` (text-embedding-v4)."""

    def __init__(self, settings: Settings, *, timeout_sec: float = 30.0):
        self._settings = settings
        api_key = settings.resolve_openai_api_key()
        if api_key is None:
            raise RuntimeError("No OPENAI_API_KEY or DASHSCOPE_API_KEY configured for embeddings.")
        self._client = AsyncOpenAI(
            api_key=api_key.get_secret_value(),
            base_url=settings.openai_base_url,
            timeout=timeout_sec,
        )

    async def embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        resp = await self._client.embeddings.create(
            model=self._settings.embedding_model,
            input=texts,
        )
        return [list(item.embedding) for item in resp.data]


class HttpRerankClient:
    """Async rerank client supporting DashScope native and OpenAI/Cohere-compatible endpoints."""

    def __init__(self, settings: Settings, *, timeout_sec: float = 30.0):
        self._settings = settings
        self._timeout = timeout_sec
        api_key = settings.resolve_rerank_api_key()
        if api_key is None or not settings.rerank_url:
            raise RuntimeError("RERANK_API_KEY and RERANK_URL must be configured for reranking.")
        self._api_key = api_key

    async def rerank(
        self, query: str, documents: list[str], top_n: int = 3
    ) -> list[tuple[int, float]]:
        if not documents:
            return []

        url = self._settings.rerank_url
        auth_scheme = "Bearer"
        headers = {
            "Authorization": f"{auth_scheme} {self._api_key.get_secret_value()}",
            "Content-Type": "application/json",
        }

        is_dashscope_native = "/services/rerank/" in url
        if is_dashscope_native:
            payload: dict[str, Any] = {
                "model": self._settings.rerank_model,
                "input": {"query": query, "documents": documents},
                "parameters": {"top_n": min(top_n, len(documents)), "return_documents": False},
            }
        else:
            payload = {
                "model": self._settings.rerank_model,
                "query": query,
                "documents": documents,
                "top_n": min(top_n, len(documents)),
            }

        async with httpx.AsyncClient(timeout=self._timeout) as client:
            resp = await client.post(url, headers=headers, json=payload)
            resp.raise_for_status()
            data = resp.json()

        raw_results = data.get("output", {}).get("results") or data.get("results") or []
        ranked: list[tuple[int, float]] = []
        for item in raw_results:
            idx = int(item.get("index", 0))
            score = float(item.get("relevance_score", item.get("score", 0.0)))
            ranked.append((idx, score))
        ranked.sort(key=lambda pair: pair[1], reverse=True)
        return ranked[:top_n]
