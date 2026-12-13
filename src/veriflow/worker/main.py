"""One worker processes one renewable delivery at a time, draining on SIGTERM."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import uuid

from veriflow.eval.dataset import get_builtin_smoke_tasks
from veriflow.harness.engine import HarnessEngine
from veriflow.protocols import CheckpointStore, Delivery, LeaseLost, ReliableTaskQueue
from veriflow.runtime import RuntimeContainer, build_runtime
from veriflow.schemas import BenchmarkTask, TaskRecord

logger = logging.getLogger("veriflow.worker")


async def _process(
    delivery: Delivery,
    queue: ReliableTaskQueue,
    store: CheckpointStore,
    harness: HarnessEngine,
    catalog: dict[str, BenchmarkTask],
) -> None:
    """The database owns the run configuration. Redis carries only routing metadata."""
    run_id = str(delivery.payload["run_id"])
    task_id = str(delivery.payload["task_id"])
    task = catalog[task_id]
    run = await store.get_run(run_id)
    if run is None or task.split != run.dataset_split:
        raise ValueError("Missing run or incompatible task split")
    max_steps = int(run.config_json.get("max_steps", delivery.payload.get("max_steps", 4)))
    record = TaskRecord(
        task_exec_id=f"{run_id}:{task_id}",
        run_id=run_id,
        task_id=task_id,
        worker_id=delivery.consumer,
        max_steps=max_steps,
    )

    async def still_owned() -> bool:
        async with asyncio.timeout(delivery.ttl_sec / 3):
            return await queue.renew(delivery)

    epoch = await store.claim_task(record, owns_lease=still_owned)
    await harness.execute_task(
        run_id=run_id, task=task, mode=run.mode, max_steps=max_steps, epoch=epoch
    )
    # Recheck the fence even on terminal redelivery (commit succeeded, ACK was lost).
    await store.finalize_run_if_ready(run_id, task_id=task_id, epoch=epoch)


async def _heartbeat(queue: ReliableTaskQueue, delivery: Delivery) -> None:
    interval = delivery.ttl_sec / 3
    while True:
        await asyncio.sleep(interval)
        async with asyncio.timeout(interval):
            if not await queue.renew(delivery):
                raise LeaseLost("Heartbeat lost its delivery")


async def _consume(
    delivery: Delivery,
    queue: ReliableTaskQueue,
    store: CheckpointStore,
    harness: HarnessEngine,
    catalog: dict[str, BenchmarkTask],
) -> None:
    job = asyncio.create_task(_process(delivery, queue, store, harness, catalog))
    heartbeat = asyncio.create_task(_heartbeat(queue, delivery))
    try:
        done, _ = await asyncio.wait((job, heartbeat), return_when=asyncio.FIRST_COMPLETED)
        if heartbeat in done:
            # Loss, timeout and transport exceptions all revoke permission to run.
            await heartbeat  # Propagate the failure and cancel the job in finally.
            raise LeaseLost("Heartbeat ended")
        await job
        if not await queue.ack(delivery):
            raise LeaseLost("Acknowledgement rejected")
    finally:
        job.cancel()
        heartbeat.cancel()
        await asyncio.gather(job, heartbeat, return_exceptions=True)


def _log_failure(exc: Exception) -> None:
    # Provider/DB exceptions may contain sensitive data. Report only type and location.
    frame = exc.__traceback__
    while frame and frame.tb_next:
        frame = frame.tb_next
    logger.warning(
        "Unacknowledged delivery (%s in %s at %d)",
        type(exc).__name__,
        frame.tb_frame.f_code.co_name if frame else "-",
        frame.tb_lineno if frame else 0,
    )


async def run_worker_loop(
    container: RuntimeContainer | None = None,
    *,
    poll_timeout_sec: float = 1.0,
    max_jobs: int | None = None,
    lease_ttl_sec: float = 120,
    worker_id: str | None = None,
) -> int:
    """On any failed attempt leave the message pending for bounded idle-time recovery."""
    worker_id = worker_id or f"worker-{uuid.uuid4().hex}"
    rt = container or build_runtime(worker_id=worker_id)
    if not isinstance(rt.queue, ReliableTaskQueue) or not isinstance(rt.store, CheckpointStore):
        raise TypeError("Worker requires a reliable queue and checkpoint store")
    if rt.harness is None:
        raise RuntimeError("Worker requires a configured LLM provider")
    if lease_ttl_sec <= 0:
        raise ValueError("Lease TTL must be positive")
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    signals = (signal.SIGINT, signal.SIGTERM)
    catalog = {t.task_id: t for t in get_builtin_smoke_tasks()}
    processed = attempts = 0
    await rt.startup()
    try:
        for sig in signals:
            with contextlib.suppress(NotImplementedError):
                loop.add_signal_handler(sig, stop.set)
        while not stop.is_set() and (max_jobs is None or attempts < max_jobs):
            delivery = await rt.queue.reserve(
                worker_id, timeout_sec=poll_timeout_sec, ttl_sec=lease_ttl_sec
            )
            if delivery is None:
                continue
            attempts += 1
            try:
                await _consume(delivery, rt.queue, rt.store, rt.harness, catalog)
            except Exception as exc:
                _log_failure(exc)
            else:
                processed += 1
    finally:
        for sig in signals:
            with contextlib.suppress(NotImplementedError):
                loop.remove_signal_handler(sig)
        await rt.shutdown()
    return processed
