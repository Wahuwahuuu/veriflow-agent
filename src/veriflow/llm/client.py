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
import math
import random
import time
from typing import Any, cast

import httpx
from openai import APIConnectionError, APIStatusError, APITimeoutError, AsyncOpenAI, RateLimitError

from veriflow.config import Settings
from veriflow.llm.budget import InvalidBillablePayload, estimate_cost_usd
from veriflow.observability.metrics import LLM_REQUESTS_TOTAL, LLM_TOKENS_TOTAL, LLM_TTFT_SECONDS
from veriflow.schemas import LLMResponse, LLMUsage

logger = logging.getLogger("veriflow.llm")


class UsageUnavailable(RuntimeError):
    """A stream ended without billable usage. Never substitute guessed token counts."""


class OpenAICompatibleLLMClient:
    """Primary async LLM client supporting DashScope/OpenAI-compatible endpoints."""

    def __init__(
        self,
        settings: Settings,
        *,
        max_retries: int = 3,
        timeout_sec: float = 60.0,
        allow_fallback: bool = True,
    ):
        self._settings = settings
        # Preserve the existing option's meaning as a total application attempt limit.
        self._max_attempts = max(1, max_retries)
        self._allow_fallback = allow_fallback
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
            max_retries=0,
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
        for attempt in range(self._max_attempts):
            final = attempt + 1 == self._max_attempts
            fallback = bool(
                attempt
                and final
                and self._allow_fallback
                and fallback_model
                and fallback_model != primary_model
            )
            candidate = fallback_model if fallback else primary_model
            try:
                return await self._stream_once(
                    messages=messages,
                    model=candidate,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    enable_thinking=enable_thinking and not fallback,
                    used_fallback=fallback,
                )
            except (APIConnectionError, APIStatusError) as exc:
                LLM_REQUESTS_TOTAL.labels(
                    model=candidate, status="error", fallback=str(fallback)
                ).inc()
                retryable = (
                    isinstance(exc, (RateLimitError, APITimeoutError, APIConnectionError))
                    or getattr(exc, "status_code", 0) in (408, 429)
                    or getattr(exc, "status_code", 0) >= 500
                )
                if final or not retryable:
                    raise
                backoff = min(8.0, 0.5 * (2**attempt) + random.uniform(0.05, 0.25))
                logger.warning(
                    "Retrying transient LLM error",
                    extra={
                        "extra_fields": {
                            "model": candidate,
                            "attempt": attempt + 1,
                            "backoff_sec": round(backoff, 2),
                            "error_type": type(exc).__name__,
                        }
                    },
                )
                await asyncio.sleep(backoff)
        raise AssertionError("Invalid attempt count")

    async def aclose(self) -> None:
        await self._client.close()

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
        completion_tokens: int | None = None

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

        async with stream:
            async for chunk in stream:
                if chunk.choices:
                    delta = chunk.choices[0].delta
                    if delta and delta.content:
                        if ttft_ms == 0.0:
                            ttft_ms = (time.perf_counter() - t0) * 1000.0
                        chunks.append(delta.content)
                usage = getattr(chunk, "usage", None)
                if usage is not None:
                    prompt_tokens = _positive_usage(getattr(usage, "prompt_tokens", None))
                    reported = getattr(usage, "completion_tokens", None)
                    if type(reported) is not int or reported < 0:
                        raise UsageUnavailable("Missing or invalid completion usage")
                    completion_tokens = reported
                    total = getattr(usage, "total_tokens", None)
                    if total is not None and total != prompt_tokens + reported:
                        raise UsageUnavailable("Inconsistent completion usage")

        latency_ms = (time.perf_counter() - t0) * 1000.0
        if ttft_ms == 0.0:
            ttft_ms = latency_ms

        content = "".join(chunks)
        if (
            completion_tokens is None
            or prompt_tokens <= 0
            or completion_tokens < 0
            or (content and completion_tokens == 0)
        ):
            LLM_REQUESTS_TOTAL.labels(
                model=model, status="missing_usage", fallback=str(used_fallback)
            ).inc()
            raise UsageUnavailable("Completion did not include valid API usage")

        total_tokens = prompt_tokens + completion_tokens
        cost = estimate_cost_usd(model, prompt_tokens, completion_tokens)

        LLM_REQUESTS_TOTAL.labels(model=model, status="ok", fallback=str(used_fallback)).inc()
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


def _positive_usage(value: object) -> int:
    if type(value) is not int or value <= 0:
        raise UsageUnavailable("Missing or invalid retrieval usage")
    return value


def validate_vector(values: list[float]) -> list[float]:
    if (
        len(values) != 1024
        or not any(values)
        or not all(type(v) in (int, float) and math.isfinite(v) and abs(v) < 3.4e38 for v in values)
    ):
        raise ValueError("Expected a nonzero finite 1024-D embedding")
    return values


def validate_ranking(
    ranking: list[tuple[int, float]], n: int, top_n: int
) -> list[tuple[int, float]]:
    if (
        top_n < 1
        or len(ranking) != min(top_n, n)
        or any(
            type(i) is not int
            or not 0 <= i < n
            or type(score) not in (int, float)
            or not math.isfinite(score)
            for i, score in ranking
        )
        or len({i for i, _ in ranking}) != len(ranking)
    ):
        raise ValueError("Invalid or incomplete reranking")
    return sorted(ranking, key=lambda pair: (-pair[1], pair[0]))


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
            max_retries=0,
        )

    async def embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        return (await self.embed_with_usage(texts))[0]

    async def aclose(self) -> None:
        await self._client.close()

    async def embed_with_usage(self, texts: list[str]) -> tuple[list[list[float]], int]:
        if not 1 <= len(texts) <= 10 or not all(t.strip() for t in texts):
            raise ValueError("Embedding batch must contain one to ten texts")
        resp = await self._client.embeddings.create(
            model=self._settings.embedding_model,
            dimensions=1024,
            encoding_format="float",
            input=texts,
        )
        tokens = _positive_usage(getattr(getattr(resp, "usage", None), "total_tokens", None))
        try:
            if (
                len(resp.data) != len(texts)
                or any(type(item.index) is not int for item in resp.data)
                or sorted(item.index for item in resp.data) != list(range(len(texts)))
            ):
                raise ValueError("Missing or duplicate embedding index")
            return [
                validate_vector(list(item.embedding))
                for item in sorted(resp.data, key=lambda v: v.index)
            ], tokens
        except (ValueError, TypeError, AttributeError) as exc:
            raise InvalidBillablePayload(tokens) from exc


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

        return (await self.rerank_with_usage(query, documents, top_n))[0]

    async def rerank_with_usage(
        self, query: str, documents: list[str], top_n: int
    ) -> tuple[list[tuple[int, float]], int]:
        if not query.strip() or not documents or top_n < 1 or not all(d.strip() for d in documents):
            raise ValueError("Invalid rerank request")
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

        tokens = _positive_usage((data.get("usage") or {}).get("total_tokens"))
        try:
            raw_results = data.get("output", {}).get("results") or data.get("results") or []
            ranked = [
                (item.get("index"), item.get("relevance_score", item.get("score")))
                for item in raw_results
            ]
            return validate_ranking(ranked, len(documents), top_n), tokens
        except (ValueError, TypeError, AttributeError) as exc:
            raise InvalidBillablePayload(tokens) from exc
