"""Safe live API connectivity probe for migrated `.env.local` credentials.

SECURITY GUARANTEE: Never prints, echoes, or writes any API key, token, or Authorization header.
"""

from __future__ import annotations

import asyncio
import json

from veriflow.config import get_settings
from veriflow.llm.client import HttpRerankClient, OpenAICompatibleLLMClient, OpenAIEmbeddingClient


async def main() -> int:
    settings = get_settings()
    report: dict[str, object] = {
        "env_summary": settings.safe_public_summary(),
        "probes": {},
    }
    probes: dict[str, object] = {}
    all_ok = True

    # 1. Primary Chat Model (`OPENAI_MODEL`, e.g., qwen-plus)
    try:
        llm = OpenAICompatibleLLMClient(settings, max_retries=1, timeout_sec=30.0)
        resp = await llm.complete(
            [{"role": "user", "content": "Reply with exactly one word: PONG"}],
            model=settings.openai_model,
            max_tokens=16,
            enable_thinking=False,
        )
        probes["chat_primary"] = {
            "ok": True,
            "model": resp.model,
            "ttft_ms": resp.ttft_ms,
            "latency_ms": resp.latency_ms,
            "reply_preview": resp.content.strip()[:24],
        }
    except Exception as exc:
        all_ok = False
        probes["chat_primary"] = {"ok": False, "error_type": type(exc).__name__}

    # 2. Fast Fallback Model (`FAST_MODEL`, e.g., qwen-flash)
    try:
        llm = OpenAICompatibleLLMClient(settings, max_retries=1, timeout_sec=30.0)
        resp = await llm.complete(
            [{"role": "user", "content": "Reply with exactly one word: OK"}],
            model=settings.fast_model,
            max_tokens=16,
            enable_thinking=False,
        )
        probes["chat_fast"] = {
            "ok": True,
            "model": resp.model,
            "ttft_ms": resp.ttft_ms,
            "latency_ms": resp.latency_ms,
            "reply_preview": resp.content.strip()[:24],
        }
    except Exception as exc:
        all_ok = False
        probes["chat_fast"] = {"ok": False, "error_type": type(exc).__name__}

    # 3. Embedding Model (`EMBEDDING_MODEL`, e.g., text-embedding-v4)
    try:
        emb = OpenAIEmbeddingClient(settings, timeout_sec=30.0)
        vecs = await emb.embed(["pandas merge index alignment anti-pattern"])
        probes["embedding"] = {
            "ok": bool(vecs and len(vecs[0]) > 0),
            "model": settings.embedding_model,
            "dim": len(vecs[0]) if vecs else 0,
        }
    except Exception as exc:
        all_ok = False
        probes["embedding"] = {"ok": False, "error_type": type(exc).__name__}

    # 4. Rerank Model (`RERANK_MODEL`, e.g., qwen3-rerank)
    try:
        reranker = HttpRerankClient(settings, timeout_sec=30.0)
        ranked = await reranker.rerank(
            query="How to fix pandas KeyError after dropna?",
            documents=[
                "Reset DataFrame index after filtering rows before integer positional access.",
                "Use matplotlib Agg backend in headless Docker containers.",
            ],
            top_n=2,
        )
        probes["rerank"] = {
            "ok": bool(ranked),
            "model": settings.rerank_model,
            "top_index": ranked[0][0] if ranked else None,
            "top_score": round(ranked[0][1], 4) if ranked else None,
        }
    except Exception as exc:
        all_ok = False
        probes["rerank"] = {"ok": False, "error_type": type(exc).__name__}

    report["probes"] = probes
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
