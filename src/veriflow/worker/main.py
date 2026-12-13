"""Async worker daemon consuming TaskQueue with distributed lease locking & SIGTERM handling."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import uuid

from veriflow.eval.dataset import get_builtin_smoke_tasks
from veriflow.runtime import RuntimeContainer, build_runtime
from veriflow.schemas import BenchmarkTask, RunMode

logger = logging.getLogger("veriflow.worker")


async def run_worker_loop(
    container: RuntimeContainer | None = None,
    *,
    poll_timeout_sec: float = 1.0,
    max_jobs: int | None = None,
) -> int:
    """Consume jobs from TaskQueue and run HarnessEngine under a distributed lease lock."""
    worker_id = f"worker-{uuid.uuid4().hex[:8]}"
    rt = container or build_runtime(worker_id=worker_id)
    await rt.startup()

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop_event.set)

    task_catalog: dict[str, BenchmarkTask] = {
        t.task_id: t for t in get_builtin_smoke_tasks()
    }
    processed = 0

    logger.info("Worker started", extra={"extra_fields": {"worker_id": worker_id}})
    try:
        while not stop_event.is_set():
            if max_jobs is not None and processed >= max_jobs:
                break
            job = await rt.queue.dequeue(timeout_sec=poll_timeout_sec)
            if job is None:
                continue

            run_id = str(job["run_id"])
            task_id = str(job["task_id"])
            mode = RunMode(str(job.get("mode", RunMode.HARNESS.value)))
            raw_steps = job.get("max_steps", rt.settings.veriflow_max_steps)
            max_steps = (
                int(raw_steps)
                if isinstance(raw_steps, (int, str))
                else rt.settings.veriflow_max_steps
            )

            lock_key = f"{run_id}:{task_id}"
            acquired = await rt.queue.acquire_lock(lock_key, owner=worker_id, ttl_sec=120)
            if not acquired:
                logger.info(
                    "Task lease already held by another worker; skipping",
                    extra={"extra_fields": {"lock_key": lock_key}},
                )
                continue

            try:
                task = task_catalog.get(task_id)
                if task is None or rt.harness is None:
                    logger.error(
                        "Cannot process queued task (missing task or LLM provider)",
                        extra={"extra_fields": {"task_id": task_id}},
                    )
                    continue
                await rt.harness.execute_task(
                    run_id=run_id, task=task, mode=mode, max_steps=max_steps
                )
                processed += 1
            finally:
                await rt.queue.release_lock(lock_key, owner=worker_id)
    finally:
        await rt.shutdown()
        logger.info(
            "Worker stopped cleanly",
            extra={"extra_fields": {"worker_id": worker_id, "processed": processed}},
        )
    return processed
