"""Version-scoped retrieval. Formal batches require both metered transports."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from pathlib import Path
from typing import Any

from veriflow.eval.dataset import STDLIB_311
from veriflow.llm.budget import BatchBudget, retrieval_quote
from veriflow.llm.client import validate_ranking, validate_vector
from veriflow.protocols import (
    EmbeddingProvider,
    ExperienceStore,
    MeteredEmbedding,
    MeteredReranker,
    RerankProvider,
    StateStore,
)
from veriflow.rsi.artifacts import dump
from veriflow.rsi.validation import validate_rule
from veriflow.schemas import ExperienceRule
from veriflow.store.recall import terms

logger = logging.getLogger("veriflow.rsi.retriever")
QUERY_BYTES = 1400
MIN_RERANK_SCORE = 0.35


def domain_match(libraries: list[str], tags: list[str]) -> bool:
    """Generic helpers such as os never establish a library-domain match."""

    def normalize(values: list[str]) -> set[str]:
        return {x.partition(".")[0].casefold() for x in values}

    given = normalize(libraries)
    target = normalize(tags)
    if "zipfile" in given and "zipfile" not in target:
        return False
    specific = given - STDLIB_311
    return not specific or bool(specific & target)


def _artifact(root: Path, key: str) -> Path:
    return root / (hashlib.sha256(key.encode()).hexdigest() + ".json")


def public_query(query: str) -> str:
    # Drop quoted task literals, including example paths and credential-shaped fixtures.
    text = re.sub(r"""(['"]).*?\1""", " ", query)
    return " ".join(text.split()).encode()[:QUERY_BYTES].decode(errors="ignore")


class HybridExperienceRetriever:
    def __init__(
        self,
        *,
        store: StateStore,
        embedding: EmbeddingProvider | None = None,
        reranker: RerankProvider | None = None,
        budget: BatchBudget | None = None,
    ):
        self._store = store
        self._embedding = embedding
        self._reranker = reranker
        self._budget = budget
        self._vectors: dict[str, tuple[str, list[float]]] = {}
        self._cache: Path | None = None

    async def prefetch(self, cache: Path, batch: str, queries: dict[str, str]) -> None:
        """Batch query embeddings. Persist only vectors and scores, never prompts."""
        if (
            not self._budget
            or not isinstance(self._embedding, MeteredEmbedding)
            or not isinstance(self._reranker, MeteredReranker)
        ):
            raise RuntimeError("Missing metered retrieval")
        if not 1 <= len(queries) <= 10 or not all(queries.values()):
            raise ValueError("Invalid query batch")
        self._cache = cache
        cache.mkdir(exist_ok=True)
        texts = list(queries.values())
        path = _artifact(cache, batch + json.dumps(list(queries.items())))
        if path.exists():
            vectors = json.loads(path.read_bytes())
        else:
            embed = self._embedding.embed_with_usage
            vectors = await self._budget.request_input(
                batch, "text-embedding-v4", retrieval_quote("".join(texts)), lambda: embed(texts)
            )
            if len(vectors) != len(texts):
                raise ValueError("Incomplete query embeddings")
            dump(path, [validate_vector(row) for row in vectors])
        for (key, q), v in zip(queries.items(), vectors, strict=True):
            self._vectors[key] = (q, validate_vector(v))

    def ranking(self, key: str) -> list[dict[str, Any]]:
        if not self._cache:
            raise RuntimeError("Retrieval batch missing")
        rows: list[dict[str, Any]] = json.loads(_artifact(self._cache, key).read_bytes())
        return rows

    async def _query_vector(self, query: str, key: str) -> list[float] | None:
        if self._budget:
            if (
                not key
                or not isinstance(self._embedding, MeteredEmbedding)
                or not isinstance(self._reranker, MeteredReranker)
            ):
                raise RuntimeError("A controlled retrieval requires both metered providers")
            if self._cache:
                cached = self._vectors.get(key)
                if cached is None or cached[0] != query:
                    raise ValueError("Missing or changed prefetched query")
                return cached[1]
            embed = self._embedding.embed_with_usage
            rows = await self._budget.request_input(
                key + "/embed", "text-embedding-v4", retrieval_quote(query), lambda: embed([query])
            )
        elif self._embedding is not None:
            rows = await self._embedding.embed([query])
        else:
            logger.info("No query vector, offline recall only")
            return None
        if len(rows) != 1:
            raise ValueError("Wrong number of query vectors")
        return validate_vector(rows[0])

    async def retrieve(
        self,
        *,
        query: str,
        lib_tags: list[str] | None = None,
        version_tag: str | None = None,
        top_k: int = 3,
        recall_k: int = 12,
        exclude_source: str = "",
        key: str = "",
    ) -> list[ExperienceRule]:
        if not version_tag or not 1 <= top_k <= 3 or not top_k <= recall_k <= 12:
            raise ValueError("Explicit bank version and valid retrieval depth required")
        tags = lib_tags or []
        query = public_query(query)
        if not query:
            raise ValueError("Empty public query")
        if version_tag == "naive-v1":
            # Raw observations get no quality ranking, vectors or judge feedback.
            candidates = await self._store.list_experiences(version_tag=version_tag)
            words = set(terms(query))

            def order(rule: ExperienceRule) -> tuple[int, int, str]:
                return (
                    -len(set(tags) & set(rule.lib_tags)),
                    -len(words & set(terms(rule.rule_text))),
                    rule.exp_id,
                )

            chosen = sorted(
                (
                    r
                    for r in candidates
                    if r.active
                    and r.version_tag == version_tag
                    and r.source_task_id != exclude_source
                ),
                key=order,
            )[:top_k]
            for r in chosen:
                validate_rule(r.rule_text)
            return chosen

        if not isinstance(self._store, ExperienceStore):
            raise TypeError("Missing database recall")
        vector = await self._query_vector(query, key)
        hits = await self._store.hybrid_recall(
            query=query,
            lib_tags=tags,
            vector=vector,
            version_tag=version_tag,
            exclude_source=exclude_source,
            limit=recall_k,
        )
        if any(
            not r.active or r.version_tag != version_tag or r.source_task_id == exclude_source
            for r, _ in hits
        ):
            raise ValueError("Unexpected retrieval provenance")
        docs = [validate_rule(r.rule_text) for r, _ in hits]
        audit: list[dict[str, Any]] = []
        ranked: list[tuple[int, float]]
        if not hits:
            ranked = []
        elif self._budget:
            if not isinstance(self._reranker, MeteredReranker):
                raise RuntimeError("Missing reranker")
            rerank = self._reranker.rerank_with_usage
            ranked = await self._budget.request_input(
                key + "/rerank",
                "qwen3-rerank",
                retrieval_quote(query, docs),
                lambda: rerank(query, docs, len(docs)),
            )
        elif self._reranker is not None:
            ranked = await self._reranker.rerank(query, docs, len(docs))
        else:
            # No unscored injection in offline mode.
            return []
        if hits:
            ranked = validate_ranking(ranked, len(hits), len(hits))
        for idx, relevance in ranked:
            rule, first = hits[idx]
            aligned = domain_match(rule.lib_tags, tags)
            audit.append(
                dict(
                    exp_id=rule.exp_id,
                    first=first,
                    relevance=relevance,
                    domain_match=aligned,
                    score=round(0.7 * relevance + 0.3 * first, 12),
                    eligible=aligned and relevance >= MIN_RERANK_SCORE,
                )
            )
        audit.sort(key=lambda r: (-r["score"], r["exp_id"]))
        if self._cache:
            dump(_artifact(self._cache, key), audit)
        lookup = {r.exp_id: r for r, _ in hits}
        return [lookup[item["exp_id"]] for item in audit if item["eligible"]][:top_k]
