"""Two independent ranked lists, then tag/utility fusion. No approximate index."""

from __future__ import annotations

import json
import re
from typing import Any

from veriflow.llm.client import validate_vector
from veriflow.rsi.validation import cosine
from veriflow.schemas import ExperienceRule
from veriflow.store.checkpoints import Transaction

# Keep a fixed denominator across long and short lists. A missing rank contributes zero.
DEPTH = 12

_PG = """
WITH q AS (
  SELECT websearch_to_tsquery('english',?) AS words, ?::vector AS vec, ?::text[] AS tags
), eligible AS NOT MATERIALIZED (
  SELECT * FROM experiences WHERE active AND version_tag=? AND source_task_id<>?
), words AS (
  SELECT exp_id, row_number() OVER (ORDER BY ts_rank_cd(fts_doc,q.words) DESC,exp_id) AS pos
    FROM eligible CROSS JOIN q WHERE fts_doc @@ q.words
   ORDER BY ts_rank_cd(fts_doc,q.words) DESC,exp_id LIMIT 12
), vectors AS (
  SELECT exp_id, row_number() OVER (ORDER BY embedding <=> q.vec, exp_id) AS pos
    FROM eligible CROSS JOIN q
   WHERE embedding IS NOT NULL AND q.vec IS NOT NULL AND vector_norm(embedding)>0
   ORDER BY embedding <=> q.vec,exp_id LIMIT 12
), hits AS (
  SELECT exp_id, words.pos AS w, vectors.pos AS v FROM words FULL JOIN vectors USING(exp_id)
)
SELECT e.*, e.embedding::text AS embedding_json,
    0.35 * coalesce((13-w)/12.0,0) + 0.35 * coalesce((13-v)/12.0,0)
    + 0.20 * coalesce(
        (SELECT count(*) FROM (SELECT unnest(e.lib_tags) INTERSECT SELECT unnest(q.tags)) a)
        / nullif((SELECT count(*) FROM (SELECT unnest(e.lib_tags) UNION SELECT unnest(q.tags)) b)::numeric,0),0)
    + 0.10 * coalesce(e.pass_after_inject::numeric / nullif(e.inject_count,0),0.5) AS score
FROM hits JOIN eligible e USING(exp_id) CROSS JOIN q
ORDER BY score DESC, e.exp_id LIMIT ?
"""


def decode(row: Any) -> ExperienceRule:
    row = dict(row)
    return ExperienceRule.model_validate(
        {
            **dict(row),
            "lib_tags": row["lib_tags"] if "lib_tags" in row else json.loads(row["lib_tags_json"]),
            "embedding": json.loads(row["embedding_json"]) if row["embedding_json"] else None,
        }
    )


def terms(query: str) -> list[str]:
    # No FTS operator, punctuation or raw user query can reach the search grammar.
    words = re.findall("[a-z][a-z0-9]{2,31}", query.lower())
    return list(
        dict.fromkeys(
            w
            for w in words
            if w
            not in {
                "and",
                "not",
                "the",
                "for",
                "with",
                "from",
                "that",
                "this",
                "into",
                "you",
                "should",
                "return",
                "function",
                "task",
                "func",
                "string",
            }
        )
    )[:96]


async def recall(
    tx: Transaction,
    query: str,
    tags: list[str],
    vector: list[float] | None,
    version: str,
    exclude: str,
    limit: int,
) -> list[tuple[ExperienceRule, float]]:
    if not version or not 1 <= limit <= DEPTH:
        raise ValueError("Missing version or invalid depth")
    if vector is not None:
        validate_vector(vector)
    state = await tx.one("SELECT state FROM experience_versions WHERE version_tag=?", version)
    if state and state["state"] in ("rejected", "promoted"):
        raise ValueError("Bank unavailable")
    words = terms(query)
    if tx.lock:
        rows = await (
            await tx.execute(
                _PG,
                " OR ".join(words),
                json.dumps(vector) if vector else None,
                tags,
                version,
                exclude,
                limit,
            )
        ).fetchall()
        return [(decode(row), float(row["score"])) for row in rows]

    ranks: dict[str, float] = {}
    if words:
        matches = await (
            await tx.execute(
                """
            SELECT e.exp_id FROM experience_fts JOIN experiences e ON experience_fts.rowid=e.rowid
            WHERE experience_fts MATCH ? AND e.active=1 AND e.version_tag=? AND e.source_task_id<>?
            ORDER BY bm25(experience_fts),e.exp_id LIMIT 12
        """,
                " OR ".join('"' + w + '"' for w in words),
                version,
                exclude,
            )
        ).fetchall()
        ranks = {r["exp_id"]: (DEPTH - i) / DEPTH for i, r in enumerate(matches)}
    rows = await (
        await tx.execute(
            "SELECT * FROM experiences WHERE active=1 AND version_tag=? AND source_task_id<>?",
            version,
            exclude,
        )
    ).fetchall()
    rules = [decode(r) for r in rows]
    distances = sorted(
        (-cosine(vector, r.embedding), r.exp_id) for r in rules if vector and r.embedding
    )
    vectors = {eid: (DEPTH - i) / DEPTH for i, (_, eid) in enumerate(distances[:DEPTH])}
    scored = []
    for r in rules:
        if r.exp_id in ranks or r.exp_id in vectors:
            overlap = len(set(tags) & set(r.lib_tags)) / max(1, len(set(tags) | set(r.lib_tags)))
            score = (
                0.35 * ranks.get(r.exp_id, 0)
                + 0.35 * vectors.get(r.exp_id, 0)
                + 0.20 * overlap
                + 0.10 * r.utility_score
            )
            scored.append((r, score))
    return sorted(scored, key=lambda x: (-round(x[1], 12), x[0].exp_id))[:limit]
