"""Run identical deterministic rank and snapshot cases against both storage engines."""

import pytest

from tests.test_postgres_store import store  # noqa: F401
from veriflow.protocols import ExperienceStore
from veriflow.schemas import ExperienceRule


def axis(n=0):
    return [float(i == n) for i in range(1024)]


async def test_two_ranked_channels_and_tag_utility_fusion(store):  # noqa: F811
    assert isinstance(store, ExperienceStore)
    for key, text, dim, tags, hits in [
        ("exact", "Check histogram bin boundaries.", 0, ["numpy", "matplotlib"], 3),
        ("lex", "Check histogram bounds.", 1, [], 0),
        ("vec", "Compare value counts.", 0, [], 0),
        ("other", "Check histogram values.", 0, ["numpy"], 5),
        ("excluded", "Check histogram bins.", 0, [], 5),
        ("inactive", "Check histogram cardinality.", 0, [], 5),
    ]:
        await store.save_experience(
            ExperienceRule(
                exp_id=key,
                version_tag="second" if key == "other" else "rank",
                lib_tags=tags,
                embedding=axis(dim),
                source_task_id=key,
                rule_text=text,
                active=key != "inactive",
                inject_count=5,
                pass_after_inject=hits,
            )
        )
    rules = await store.list_experiences(version_tag="rank")
    assert len(rules) == 4 and all(len(r.embedding) == 1024 for r in rules)
    args = dict(
        query="histogram",
        lib_tags=["numpy", "matplotlib"],
        version_tag="rank",
        exclude_source="excluded",
    )
    matched = await store.hybrid_recall(**args, vector=axis())
    assert [r.exp_id for r, _ in matched] == ["exact", "lex", "vec"]
    # FTS5 BM25 favors the shorter document. PostgreSQL ts_rank_cd ties on equal term frequency.
    exact, other = (11, 12) if store.backend_name == "sqlite_wal" else (12, 11)
    assert matched[0][1] == pytest.approx(0.35 * exact / 12 + 0.35 + 0.2 + 0.06)
    assert matched[1][1] == pytest.approx(0.35 * other / 12 + 0.35 * 10 / 12)
    assert matched[2][1] == pytest.approx(0.35 * 11 / 12)
    assert [r.exp_id for r, _ in await store.hybrid_recall(**args, vector=None)] == ["exact", "lex"]
    with pytest.raises(ValueError):
        await store.hybrid_recall(**args, vector=[0.0])
    assert not await store.hybrid_recall(**{**args, "query": "@!&|() ???"}, vector=None)


async def test_top_twelve_per_channel_and_stable_ties(store):  # noqa: F811
    for i in reversed(range(14)):
        await store.save_experience(
            ExperienceRule(
                exp_id=f"tie{i:02}",
                version_tag="ties",
                source_task_id="origin",
                rule_text="Pandas column order.",
                embedding=axis(),
            )
        )
    rows = await store.hybrid_recall(
        query="pandas", lib_tags=[], version_tag="ties", vector=axis(), exclude_source="target"
    )
    assert [r.exp_id for r, _ in rows] == [f"tie{i:02}" for i in range(12)]
