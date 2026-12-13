"""Independent chaos-test process using the production worker and real Docker pool."""

from __future__ import annotations

import asyncio
import json
import sys

from redis.asyncio import Redis

from tests.middleware import Middleware
from veriflow.config import Settings
from veriflow.queue.redis_queue import RedisTaskQueue
from veriflow.runtime import build_runtime
from veriflow.sandbox.docker_pool import DockerSandboxPool
from veriflow.schemas import LLMResponse, LLMUsage
from veriflow.store.postgres_store import PostgresStateStore
from veriflow.worker.main import run_worker_loop


class LoopbackLLM:
    """Every request reaches the parent before any reply or possible checkpoint."""

    def __init__(self, port):
        self.port = port

    async def complete(self, messages, **kwargs):
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        try:
            writer.write(json.dumps(messages).encode() + b"\n")
            await writer.drain()
            content = json.loads(await asyncio.wait_for(reader.readline(), timeout=5))
            return LLMResponse(
                content=content,
                model="fixture",
                usage=LLMUsage(
                    prompt_tokens=100,
                    completion_tokens=50,
                    total_tokens=150,
                    estimated_cost_usd=0.0001,
                ),
            )
        finally:
            writer.close()
            await writer.wait_closed()


async def main(schema, prefix, name, point, port, ttl):
    cfg = Settings(
        _env_file=None,
        veriflow_mode="production",
        veriflow_log_level="WARNING",
        veriflow_sandbox_pool_size=1,
    )
    env = Middleware(cfg, schema)
    async with Redis.from_url(cfg.veriflow_redis_url, decode_responses=True) as events:

        async def gate(stage, value):
            await events.set(f"{prefix}:{stage}", value)
            async with asyncio.timeout(45):
                while not await events.exists(f"{prefix}:go:{stage}"):
                    await asyncio.sleep(0.02)

        class ObservedStore(PostgresStateStore):
            async def claim_task(self, *args, **kwargs):
                epoch = await super().claim_task(*args, **kwargs)
                if name == "B":
                    await gate("takeover", epoch)
                return epoch

            async def commit_checkpoint(self, task, trace=None, **kwargs):
                saved = await super().commit_checkpoint(task, trace, **kwargs)
                if name == "A" and trace is not None:
                    label = f"{trace.step_idx}:{trace.phase.value}"
                    if label == point or (point == "heartbeat" and label == "0:generate"):
                        await gate("paused", label)
                return saved

        class ObservedQueue(RedisTaskQueue):
            async def reserve(self, *args, **kwargs):
                await events.set(f"{prefix}:polling:{name}", 1, nx=True)
                return await super().reserve(*args, **kwargs)

        class ObservedPool(DockerSandboxPool):
            async def _evaluate(self, cid, program, marker, timeout):
                if name == "A" and point == "loss":
                    # Hold the first public execution in the real sandbox. The parent
                    # checks Docker ExecIDs before it revokes the lease.
                    await events.set(prefix + ":executing", cid)
                    program = b"import time; time.sleep(30)\n"
                    timeout = 35
                return await super()._evaluate(cid, program, marker, timeout)

            async def execute(self, *args, **kwargs):
                try:
                    return await super().execute(*args, **kwargs)
                except asyncio.CancelledError:
                    await events.set(prefix + ":cancelled", 1)
                    raise

        pool = ObservedPool(cfg)
        await events.set(f"{prefix}:pool:{name}", pool.pool_id)
        rt = build_runtime(
            cfg,
            worker_id=name,
            llm_override=LoopbackLLM(int(port)),
            sandbox_override=pool,
            store_override=ObservedStore(env.dsn),
            queue_override=ObservedQueue(cfg.veriflow_redis_url, queue_key=prefix),
        )
        processed = await run_worker_loop(
            rt, worker_id=name, lease_ttl_sec=float(ttl), poll_timeout_sec=0.1, max_jobs=1
        )
        await events.set(f"{prefix}:processed:{name}", processed)


if __name__ == "__main__":
    asyncio.run(main(*sys.argv[1:]))
