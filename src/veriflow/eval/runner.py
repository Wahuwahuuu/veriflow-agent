"""Batch evaluation runner computing multi-dimensional benchmark metrics."""

from __future__ import annotations

import uuid

from veriflow.config import Settings
from veriflow.eval.summary import build_summary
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

        summary = build_summary(run, results)
        await self._store.update_run(
            effective_run_id,
            status="completed",
            metrics_json=summary.model_dump(exclude={"run", "tasks"}),
        )
        refreshed = await self._store.get_run(effective_run_id)
        assert refreshed is not None
        return build_summary(refreshed, results)
