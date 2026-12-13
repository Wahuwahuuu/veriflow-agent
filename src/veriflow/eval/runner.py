"""One entry point for queued work, inline runs and controlled evaluations."""

from __future__ import annotations

import uuid

from veriflow.config import Settings
from veriflow.eval.catalog import TaskCatalog, check_mode
from veriflow.eval.summary import build_summary
from veriflow.harness.engine import HarnessEngine
from veriflow.protocols import CheckpointStore, StateStore
from veriflow.rsi.retriever import HybridExperienceRetriever
from veriflow.schemas import (
    BenchmarkTask,
    DatasetSplit,
    RunMode,
    RunRecord,
    RunSummaryResponse,
    TaskRecord,
    TaskStatus,
)


class EvalRunner:
    def __init__(
        self,
        *,
        settings: Settings,
        store: StateStore,
        harness: HarnessEngine,
        retriever: HybridExperienceRetriever | None = None,
        catalog: TaskCatalog | None = None,
    ):
        self._settings = settings
        self._store = store
        self._harness = harness
        self._retriever = retriever
        self._catalog = catalog or TaskCatalog()

    async def execute_one(
        self, *, run_id: str, task: BenchmarkTask, epoch: int | None = None
    ) -> TaskRecord:
        """Use the persisted run. Completed redeliveries have no retrieval or usage effects."""
        run = await self._store.get_run(run_id)
        if run is None or task.split != run.dataset_split:
            raise ValueError("Missing run or task split mismatch")
        expected = run.config_json.get("task_ids")
        if not isinstance(expected, list) or task.task_id not in expected:
            raise ValueError("Task outside persisted selection")
        if task.task_id.startswith("BigCodeBench/"):
            check_mode(run.dataset_split, run.mode)
            if self._catalog.select(task.split, [task.task_id])[0] != task:
                raise ValueError("Task differs from frozen catalog")
            if run.model_name != self._settings.openai_model:
                raise ValueError("Worker model differs from run")
        existing = await self._store.get_task(run_id, task.task_id)
        if existing and existing.status in (TaskStatus.SUCCEEDED, TaskStatus.FAILED):
            return existing

        experiences = []
        if run.mode in (RunMode.NAIVE_MEMORY, RunMode.GATED_RSI) and self._retriever is not None:
            experiences = await self._retriever.retrieve(
                query=task.instruct_prompt,
                lib_tags=task.libs,
                version_tag=None if run.mode == RunMode.NAIVE_MEMORY else run.rsi_version,
                top_k=3,
            )
        rec = await self._harness.execute_task(
            run_id=run_id,
            task=task,
            mode=run.mode,
            max_steps=run.config_json.get("max_steps"),
            experiences=experiences,
            epoch=epoch,
        )
        if run.dataset_split == DatasetSplit.EVOLUTION and rec.final_passed is not None:
            for exp in experiences:
                await self._store.update_experience_utility(exp.exp_id, passed=rec.final_passed)
        return rec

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
        rid = run_id or f"run-{uuid.uuid4().hex[:10]}"
        run = await self._store.get_run(rid)
        ids = [t.task_id for t in tasks]
        if not ids or len(set(ids)) != len(ids):
            raise ValueError("Empty or duplicate tasks")
        if any(t.split != dataset_split for t in tasks) or (
            run is not None and run.dataset_split != dataset_split
        ):
            raise ValueError("Refusing to mix dataset splits in a run")
        steps = max_steps or self._settings.veriflow_max_steps
        if run is None:
            run = RunRecord(
                run_id=rid,
                mode=mode,
                dataset_split=dataset_split,
                model_name=self._settings.openai_model,
                rsi_version=rsi_version,
                status="running",
                config_json={"max_steps": steps, "task_ids": ids, "task_count": len(ids)},
            )
            await self._store.create_run(run)
        elif (
            run.mode != mode
            or run.model_name != self._settings.openai_model
            or run.rsi_version != rsi_version
            or run.config_json.get("task_ids") != ids
            or run.config_json.get("max_steps") != steps
        ):
            raise ValueError("Configuration differs from persisted run")

        results = [await self.execute_one(run_id=rid, task=t) for t in tasks]
        if isinstance(self._store, CheckpointStore):
            run = await self._store.finalize_run_if_ready(rid)
        else:
            metrics = build_summary(run, results).model_dump(exclude={"run", "tasks"})
            await self._store.update_run(rid, status="completed", metrics_json=metrics)
            run = run.model_copy(update={"status": "completed", "metrics_json": metrics})
        return build_summary(run, results)
