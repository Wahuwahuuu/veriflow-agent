"""Hybrid ReasoningBank retriever: Lexical + Embedding Cosine + Qwen3-Rerank + Utility Score."""

from __future__ import annotations

import logging
import math
import re

from veriflow.protocols import EmbeddingProvider, RerankProvider, StateStore
from veriflow.schemas import ExperienceRule

logger = logging.getLogger("veriflow.rsi.retriever")
_TOKEN_RE = re.compile(r"[a-zA-Z0-9_]+")


def _cosine(a: list[float], b: list[float]) -> float:
    if len(a) != len(b) or not a:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


def _lexical_score(query: str, rule: ExperienceRule, lib_tags: list[str]) -> float:
    q_tokens = set(_TOKEN_RE.findall(query.lower()))
    r_tokens = set(_TOKEN_RE.findall(rule.rule_text.lower()))
    overlap = len(q_tokens & r_tokens) / max(1, min(len(q_tokens), len(r_tokens)))
    lib_bonus = 0.35 if (lib_tags and set(lib_tags) & set(rule.lib_tags)) else 0.0
    return overlap + lib_bonus


class HybridExperienceRetriever:
    """Two-stage Hybrid Recall (Lexical + Vector) followed by optional Qwen3-Rerank."""

    def __init__(
        self,
        *,
        store: StateStore,
        embedding: EmbeddingProvider | None = None,
        reranker: RerankProvider | None = None,
    ):
        self._store = store
        self._embedding = embedding
        self._reranker = reranker

    async def retrieve(
        self,
        *,
        query: str,
        lib_tags: list[str] | None = None,
        version_tag: str | None = None,
        top_k: int = 3,
        recall_k: int = 12,
    ) -> list[ExperienceRule]:
        candidates = await self._store.list_experiences(active_only=True, version_tag=version_tag)
        if not candidates:
            return []

        query_vec: list[float] | None = None
        if self._embedding is not None and any(c.embedding is not None for c in candidates):
            try:
                vecs = await self._embedding.embed([query])
                query_vec = vecs[0] if vecs else None
            except Exception:
                logger.warning("Embedding lookup failed; falling back to lexical recall")

        scored: list[tuple[float, ExperienceRule]] = []
        tags = lib_tags or []
        for rule in candidates:
            lex = _lexical_score(query, rule, tags)
            vec = _cosine(query_vec, rule.embedding) if (query_vec and rule.embedding) else 0.0
            score = 0.55 * lex + 0.30 * vec + 0.15 * rule.utility_score
            scored.append((score, rule))

        scored.sort(key=lambda item: item[0], reverse=True)
        shortlist = [r for _, r in scored[:recall_k]]

        if self._reranker is not None and len(shortlist) > 1:
            try:
                ranked = await self._reranker.rerank(
                    query=query,
                    documents=[r.rule_text for r in shortlist],
                    top_n=top_k,
                )
                return [shortlist[idx] for idx, _ in ranked if 0 <= idx < len(shortlist)]
            except Exception:
                logger.warning("Rerank call failed; using hybrid first-stage ordering")

        return shortlist[:top_k]
