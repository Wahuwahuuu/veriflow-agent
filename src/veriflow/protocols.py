"""Core architectural Protocols decoupling Harness/API from concrete infrastructure.

All concrete backends (DockerSandboxPool, PostgresStateStore, RedisTaskQueue)
MUST preserve these contracts.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from veriflow.schemas import (
    ExperienceRule,
    GateVerdict,
    LLMResponse,
    RunRecord,
    SandboxResult,
    StepPhase,
    StepTrace,
    TaskRecord,
)


@runtime_checkable
class SandboxBackend(Protocol):
    """Isolated code execution runtime (Hardened Docker Warm Pool in prod, subprocess in dev)."""

    backend_name: str

    async def start(self) -> None:
        """Warm up container pool or initialize runtime."""
        ...

    async def stop(self) -> None:
        """Gracefully tear down containers and clean up orphans."""
        ...

    async def execute(
        self,
        code: str,
        test_code: str,
        timeout_sec: int | None = None,
    ) -> SandboxResult:
        """Execute candidate code + test harness in an isolated workspace."""
        ...

    async def health_check(self) -> dict[str, object]:
        """Return pool size, idle/active count, and readiness."""
        ...


@runtime_checkable
class StateStore(Protocol):
    """Persistent store for runs, task state machine, step checkpoints, and experiences."""

    backend_name: str

    async def init(self) -> None: ...
    async def close(self) -> None: ...

    async def create_run(self, run: RunRecord) -> None: ...
    async def update_run(
        self, run_id: str, *, status: str, metrics_json: dict[str, object]
    ) -> None: ...
    async def get_run(self, run_id: str) -> RunRecord | None: ...
    async def list_runs(self, limit: int = 20) -> list[RunRecord]: ...

    async def upsert_task(self, task: TaskRecord) -> None: ...
    async def get_task(self, run_id: str, task_id: str) -> TaskRecord | None: ...
    async def list_tasks(self, run_id: str) -> list[TaskRecord]: ...

    async def get_step_by_idempotency_key(self, idempotency_key: str) -> StepTrace | None: ...
    async def record_step(self, trace: StepTrace) -> None: ...
    async def list_steps(self, run_id: str, task_id: str | None = None) -> list[StepTrace]: ...

    async def save_experience(self, rule: ExperienceRule) -> None: ...
    async def list_experiences(
        self, *, active_only: bool = True, version_tag: str | None = None
    ) -> list[ExperienceRule]: ...
    async def update_experience_utility(self, exp_id: str, *, passed: bool) -> None: ...
    async def promote_experiences(self, candidate_version: str, target_version: str) -> int: ...
    async def record_gate_audit(self, verdict: GateVerdict) -> None: ...

    async def has_step(
        self, run_id: str, task_id: str, step_idx: int, phase: StepPhase
    ) -> bool: ...


@runtime_checkable
class TaskQueue(Protocol):
    """Async job queue, distributed lease lock, and rate limiter."""

    backend_name: str

    async def init(self) -> None: ...
    async def close(self) -> None: ...

    async def enqueue(self, payload: dict[str, object]) -> None: ...
    async def dequeue(self, timeout_sec: float = 1.0) -> dict[str, object] | None: ...
    async def acquire_lock(self, key: str, owner: str, ttl_sec: int = 60) -> bool: ...
    async def release_lock(self, key: str, owner: str) -> None: ...
    async def allow_request(self, bucket: str, limit: int, window_sec: int) -> bool: ...


@runtime_checkable
class LLMProvider(Protocol):
    """Async chat completion provider with TTFT & token usage telemetry."""

    async def complete(
        self,
        messages: list[dict[str, str]],
        *,
        model: str | None = None,
        temperature: float = 0.0,
        max_tokens: int = 2048,
        enable_thinking: bool = False,
    ) -> LLMResponse: ...


@runtime_checkable
class EmbeddingProvider(Protocol):
    async def embed(self, texts: list[str]) -> list[list[float]]: ...


@runtime_checkable
class RerankProvider(Protocol):
    async def rerank(
        self, query: str, documents: list[str], top_n: int = 3
    ) -> list[tuple[int, float]]: ...
