"""Reference checks for version isolation, ranking and controlled provider failures."""

from unittest.mock import AsyncMock

import pytest

from veriflow.llm.budget import BatchBudget, BatchBudgetExhausted
from veriflow.protocols import ExperienceStore, MeteredEmbedding, MeteredReranker
from veriflow.rsi.retriever import HybridExperienceRetriever
from veriflow.schemas import ExperienceRule


def rule(eid, tag="candidate"):
    return ExperienceRule(
        exp_id=eid, version_tag=tag, source_task_id="elsewhere", rule_text="Check column order."
    )


async def test_rerank_full_shortlist_and_deterministic_ties(tmp_path):
    store = AsyncMock(spec=ExperienceStore)
    store.hybrid_recall.return_value = [(rule(str(i)), 0.5) for i in reversed(range(5))]
    embedding = AsyncMock(spec=MeteredEmbedding)
    embedding.embed_with_usage.return_value = ([[0.1] * 1024], 21)
    rerank = AsyncMock(spec=MeteredReranker)
    rerank.rerank_with_usage.return_value = ([(1, 0.9), (4, 0.9), (2, 0.5), (0, 0.3), (3, 0.2)], 84)
    budget = BatchBudget.for_stage(tmp_path, "gate", {})
    client = HybridExperienceRetriever(
        store=store, embedding=embedding, reranker=rerank, budget=budget
    )
    selected = await client.retrieve(
        query="Check arrays", version_tag="candidate", exclude_source="target", key="one"
    )
    assert [r.exp_id for r in selected] == ["0", "3", "2"]
    assert rerank.rerank_with_usage.await_args.args[-1] == 5
    assert not store.list_experiences.await_count and len(budget.charges) == 2
    assert store.hybrid_recall.await_args.kwargs["exclude_source"] == "target"
    assert [c.prompt_tokens for c in budget.charges] == [21, 84]


async def test_final_fusion_preserves_initial_signal():
    store = AsyncMock(spec=ExperienceStore)
    store.hybrid_recall.return_value = [(rule(str(i)), 1.0 if i == 0 else 0.05) for i in range(12)]
    rerank = AsyncMock(spec=MeteredReranker)
    rerank.rerank.return_value = [(i, 1 - k / 12) for k, i in enumerate([1, 2, 0, *range(3, 12)])]
    result = await HybridExperienceRetriever(store=store, reranker=rerank).retrieve(
        query="pandas", version_tag="candidate"
    )
    assert [r.exp_id for r in result] == ["0", "1", "2"]


async def test_naive_scoped_raw_notes_never_call_providers():
    store = AsyncMock(spec=ExperienceStore)
    store.list_experiences.return_value = [
        rule("future", "v1"),
        rule("pending"),
        rule("raw", "naive-v1"),
    ]
    embedding = AsyncMock(spec=MeteredEmbedding)
    client = HybridExperienceRetriever(store=store, embedding=embedding)
    with pytest.raises(ValueError):
        await client.retrieve(query="plot")
    notes = await client.retrieve(query="plot", version_tag="naive-v1")
    assert [r.exp_id for r in notes] == ["raw"]
    store.list_experiences.assert_awaited_once_with(version_tag="naive-v1")
    assert not embedding.embed.await_count


async def test_billing_or_service_failure_never_turns_into_lexical_success(tmp_path):
    store = AsyncMock(spec=ExperienceStore)
    emb = AsyncMock(spec=MeteredEmbedding)
    emb.embed_with_usage.side_effect = TimeoutError
    with pytest.raises(RuntimeError, match="metered"):
        await HybridExperienceRetriever(
            store=store, budget=BatchBudget.for_stage(tmp_path, "distill", {})
        ).retrieve(query="csv", version_tag="candidate", key="first")
    with pytest.raises(BatchBudgetExhausted):
        BatchBudget.for_stage(tmp_path, "gate", {})
    isolated = tmp_path / "transport"
    isolated.mkdir()
    budget = BatchBudget.for_stage(isolated, "gate", {})
    retriever = HybridExperienceRetriever(
        store=store, embedding=emb, reranker=AsyncMock(spec=MeteredReranker), budget=budget
    )
    with pytest.raises(TimeoutError):
        await retriever.retrieve(query="csv", version_tag="candidate", key="one")
    assert len(budget.charges) == 1 and budget.charges[0].estimated_cost_usd is None
    budget.pause()
    with pytest.raises(BatchBudgetExhausted):
        await retriever.retrieve(query="csv", version_tag="candidate", key="two")
    store.hybrid_recall.assert_not_awaited()


async def test_tiny_relevance_difference_is_not_a_full_rank_step():
    store = AsyncMock(spec=ExperienceStore)
    store.hybrid_recall.return_value = [(rule("a"), 0.8), (rule("z"), 0.2)]
    rerank = AsyncMock(spec=MeteredReranker)
    rerank.rerank.return_value = [(1, 0.8001), (0, 0.8)]
    result = await HybridExperienceRetriever(store=store, reranker=rerank).retrieve(
        query="plots", version_tag="candidate"
    )
    assert [r.exp_id for r in result] == ["a", "z"]


@pytest.mark.parametrize(
    "tags,target,relevance,expected",
    [
        (["os", "zipfile"], ["os", "pandas"], 0.99, False),
        (["zipfile"], ["zipfile"], 0.34999, False),
        (["zipfile"], ["zipfile"], 0.35, True),
        (["bs4", "requests"], ["requests"], 0.4, True),
        (["pandas", "os"], ["os", "numpy"], 1.0, False),
        (["matplotlib"], ["pandas"], 0.75, False),
        (["numpy"], ["numpy"], 0.1, False),
        (["os"], ["os"], 0.1, False),
        (["requests"], [], 0.9, False),
    ],
)
async def test_domain_and_minimum_before_fusion(tags, target, relevance, expected):
    store = AsyncMock(spec=ExperienceStore)
    item = rule("candidate-id").model_copy(update={"lib_tags": tags})
    store.hybrid_recall.return_value = [(item, 1.0)]
    rerank = AsyncMock(spec=MeteredReranker)
    rerank.rerank.return_value = [(0, relevance)]
    selected = await HybridExperienceRetriever(store=store, reranker=rerank).retrieve(
        query="array", lib_tags=target, version_tag="candidate"
    )
    assert selected == ([item] if expected else [])


async def test_no_padding_or_unscored_fallback():
    db = AsyncMock(spec=ExperienceStore)
    rows = [(rule(str(i)), 0.95) for i in range(3)]
    db.hybrid_recall.return_value = rows
    client = HybridExperienceRetriever(store=db)
    assert await client.retrieve(query="pandas", version_tag="candidate") == []
    rank = AsyncMock(spec=MeteredReranker)
    rank.rerank.return_value = [(0, 0.349), (1, 0.2), (2, 0.35)]
    assert await HybridExperienceRetriever(store=db, reranker=rank).retrieve(
        query="pandas", version_tag="candidate"
    ) == [rows[2][0]]
