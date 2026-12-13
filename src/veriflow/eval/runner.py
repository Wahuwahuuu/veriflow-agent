"""Batch evaluation runner computing multi-dimensional benchmark metrics."""

from __future__ import annotations

import uuid
from collections import Counter

from veriflow.config import Settings
from veriflow.harness.engine import HarnessEngine
from veriflow.protocols import StateStore
from veriflow.rsi.retriever import HybridExperienceRetriever
from veriflow.schemas import (
    BenchmarkTask,
    DatasetSplit,
    RunMode,
    RunRecord,
    RunSummaryResponse,
    TaskRecord,
)


class EvalRunner:
    """Runs controlled ablations across Zero-shot, Harness, Naive Memory, and Gated RSI."""

    def __init__(
        self,
        *,
        settings: Settings,
        store: StateStore,
        harness: HarnessEngine,
        retriever: HybridExperienceRetriever | None = None,
    ):
        self._settings = settings
        self._store = store
        self._harness = harness
        self._retriever = retriever

    async def execute_batch(
        self,
        *,
        tasks: list[BenchmarkTask],
        mode: RunMode,
        dataset_split: DatasetSplit = DatasetSplit.SMOKE,
        max_steps: int | None = None,
        rsi_version: str = "v0",
        run_id: str | None = None,
    ) -> RunSummaryResponse:
        effective_run_id = run_id or f"run-{uuid.uuid4().hex[:10]}"
        existing = await self._store.get_run(effective_run_id)
        if any(t.split != dataset_split for t in tasks) or (
            existing is not None and existing.dataset_split != dataset_split
        ):
            raise ValueError("Refusing to mix dataset splits in a run")
        if existing is None:
            run = RunRecord(
                run_id=effective_run_id,
                mode=mode,
                dataset_split=dataset_split,
                model_name=self._settings.openai_model,
                rsi_version=rsi_version,
                status="running",
                config_json={
                    "max_steps": max_steps or self._settings.veriflow_max_steps,
                    "task_count": len(tasks),
                },
            )
            await self._store.create_run(run)
        else:
            run = existing

        results: list[TaskRecord] = []
        for task in tasks:
            experiences = []
            if mode in (RunMode.NAIVE_MEMORY, RunMode.GATED_RSI) and self._retriever is not None:
                ver_filter = None if mode == RunMode.NAIVE_MEMORY else rsi_version
                experiences = await self._retriever.retrieve(
                    query=task.instruct_prompt,
                    lib_tags=task.libs,
                    version_tag=ver_filter,
                    top_k=3,
                )

            rec = await self._harness.execute_task(
                run_id=effective_run_id,
                task=task,
                mode=mode,
                max_steps=max_steps,
                experiences=experiences,
            )
            results.append(rec)

            # Evaluation must never feed held-out scores back into retrieval.
            if dataset_split == DatasetSplit.EVOLUTION and rec.final_passed is not None:
                for exp in experiences:
                    await self._store.update_experience_utility(
                        exp.exp_id, passed=bool(rec.final_passed)
                    )

        summary = self._build_summary(run, results)
        await self._store.update_run(
            effective_run_id,
            status="completed",
            metrics_json={
                "pass_rate": summary.pass_rate,
                "total_tokens": summary.total_tokens,
                "total_cost_usd": summary.total_cost_usd,
                "avg_latency_ms": summary.avg_latency_ms,
                "failure_breakdown": summary.failure_breakdown,
            },
        )
        refreshed = await self._store.get_run(effective_run_id)
        assert refreshed is not None
        return self._build_summary(refreshed, results)

    @staticmethod
    def _build_summary(run: RunRecord, tasks: list[TaskRecord]) -> RunSummaryResponse:
        total = len(tasks)
        passed = sum(1 for t in tasks if t.final_passed)
        pass_rate = round(passed / total, 4) if total else 0.0
        total_tokens = sum(t.total_prompt_tokens + t.total_completion_tokens for t in tasks)
        total_cost = round(sum(t.total_cost_usd for t in tasks), 6)
        avg_latency = round(sum(t.total_latency_ms for t in tasks) / total, 2) if total else 0.0
        breakdown = dict(Counter(t.failure_category.value for t in tasks))
        return RunSummaryResponse(
            run=run,
            tasks=tasks,
            pass_rate=pass_rate,
            total_tokens=total_tokens,
            total_cost_usd=total_cost,
            avg_latency_ms=avg_latency,
            failure_breakdown=breakdown,
        )
