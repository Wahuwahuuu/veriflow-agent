"""Core architectural Protocols decoupling Harness/API from concrete infrastructure.

All concrete backends (DockerSandboxPool, PostgresStateStore, RedisTaskQueue)
MUST preserve these contracts.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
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


class LeaseLost(RuntimeError):
    """The delivery or its database execution epoch no longer belongs to this attempt."""


class CheckpointConflict(RuntimeError):
    """The same logical checkpoint was submitted with a different payload."""


@runtime_checkable
class CheckpointStore(StateStore, Protocol):
    """Atomic trace + task snapshots. Epoch zero is reserved for inline work."""

    async def claim_task(
        self,
        task: TaskRecord,
        *,
        owns_lease: Callable[[], Awaitable[bool]] | None = None,
    ) -> int: ...

    async def commit_checkpoint(
        self, task: TaskRecord, trace: StepTrace | None = None, *, epoch: int | None = None
    ) -> TaskRecord: ...

    async def finalize_run_if_ready(
        self, run_id: str, *, task_id: str | None = None, epoch: int | None = None
    ) -> RunRecord: ...


def _freeze(value: object) -> object:
    if isinstance(value, Mapping):
        return MappingProxyType({k: _freeze(v) for k, v in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(v) for v in value)
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    raise TypeError("Delivery payload must be JSON data")


@dataclass(frozen=True, slots=True)
class Delivery:
    """Immutable receipt for one attempt. Never share a mutable job with the queue."""

    message_id: str
    payload: Mapping[str, object]
    consumer: str
    lease_token: str = field(repr=False)
    ttl_sec: float

    def __post_init__(self) -> None:
        object.__setattr__(self, "payload", _freeze(self.payload))

    def copy_payload(self) -> dict[str, object]:
        """Keep the legacy dequeue result mutable, including nested JSON values."""
        return dict(json.loads(json.dumps(self.payload, default=dict)))

    @property
    def lock_key(self) -> str:
        if "run_id" in self.payload and "task_id" in self.payload:
            return f"{self.payload['run_id']}:{self.payload['task_id']}"
        return f"message:{self.message_id}"


@runtime_checkable
class ReliableTaskQueue(TaskQueue, Protocol):
    """At-least-once delivery with a renewable, attempt-specific receipt."""

    async def reserve(
        self, consumer: str, *, timeout_sec: float = 1.0, ttl_sec: float = 120
    ) -> Delivery | None: ...

    async def renew(self, delivery: Delivery) -> bool: ...

    async def ack(self, delivery: Delivery) -> bool: ...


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


@runtime_checkable
class ExperienceStore(StateStore, Protocol):
    """Versioned recall, immutable per-task decisions and transactional gate writes."""

    async def hybrid_recall(
        self,
        *,
        query: str,
        lib_tags: list[str],
        vector: list[float] | None,
        version_tag: str,
        exclude_source: str,
        limit: int = 12,
    ) -> list[tuple[ExperienceRule, float]]: ...

    async def retrieval_snapshot(
        self, run_id: str, task_id: str
    ) -> list[ExperienceRule] | None: ...

    async def save_retrieval_snapshot(
        self, run_id: str, task_id: str, rules: list[ExperienceRule], *, epoch: int | None = None
    ) -> None: ...

    async def apply_calibration(self, run_id: str) -> int: ...

    async def freeze_bank(self, version: str) -> str: ...

    async def verify_bank(self, version: str, digest: str) -> None: ...

    async def commit_gate(
        self,
        verdict: GateVerdict,
        *,
        target_version: str,
        digest: str,
        evidence: dict[str, object],
    ) -> None: ...


@runtime_checkable
class MeteredEmbedding(EmbeddingProvider, Protocol):
    async def embed_with_usage(self, texts: list[str]) -> tuple[list[list[float]], int]: ...


@runtime_checkable
class MeteredReranker(RerankProvider, Protocol):
    async def rerank_with_usage(
        self, query: str, documents: list[str], top_n: int
    ) -> tuple[list[tuple[int, float]], int]: ...
