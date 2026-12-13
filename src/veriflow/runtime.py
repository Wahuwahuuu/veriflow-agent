"""Dependency injection container wiring local or production backends from Settings."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from veriflow.config import Settings, get_settings
from veriflow.eval.catalog import TaskCatalog
from veriflow.eval.runner import EvalRunner
from veriflow.harness.engine import HarnessEngine
from veriflow.llm.budget import BatchBudget
from veriflow.llm.client import HttpRerankClient, OpenAICompatibleLLMClient, OpenAIEmbeddingClient
from veriflow.observability.logging import configure_logging
from veriflow.protocols import (
    EmbeddingProvider,
    LLMProvider,
    RerankProvider,
    SandboxBackend,
    StateStore,
    TaskQueue,
)
from veriflow.queue.memory_queue import InMemoryTaskQueue
from veriflow.queue.redis_queue import RedisTaskQueue
from veriflow.rsi.retriever import HybridExperienceRetriever
from veriflow.sandbox.docker_pool import DockerSandboxPool
from veriflow.sandbox.local import LocalSubprocessSandbox
from veriflow.store.postgres_store import PostgresStateStore
from veriflow.store.sqlite_store import SQLiteStateStore


@dataclass
class RuntimeContainer:
    settings: Settings
    catalog: TaskCatalog
    store: StateStore
    queue: TaskQueue
    sandbox: SandboxBackend
    llm: LLMProvider | None
    embedding: EmbeddingProvider | None
    reranker: RerankProvider | None
    retriever: HybridExperienceRetriever
    harness: HarnessEngine | None
    eval_runner: EvalRunner | None

    async def startup(self) -> None:
        await self.store.init()
        try:
            await self.queue.init()
            await self.sandbox.start()
        except BaseException:
            await self.shutdown()
            raise

    async def shutdown(self) -> None:
        try:
            await self.sandbox.stop()
        finally:
            try:
                await self.queue.close()
            finally:
                try:
                    await self.store.close()
                finally:
                    await self.close_clients()

    async def close_clients(self) -> None:
        if isinstance(self.embedding, OpenAIEmbeddingClient):
            await self.embedding.aclose()
        if isinstance(self.llm, OpenAICompatibleLLMClient):
            await self.llm.aclose()


def build_runtime(
    settings: Settings | None = None,
    *,
    llm_override: LLMProvider | None = None,
    sandbox_override: SandboxBackend | None = None,
    store_override: StateStore | None = None,
    queue_override: TaskQueue | None = None,
    worker_id: str = "api-inline",
    batch_budget: BatchBudget | None = None,
    catalog: TaskCatalog | None = None,
) -> RuntimeContainer:
    catalog = catalog or TaskCatalog()
    cfg = settings or get_settings()
    configure_logging(cfg.veriflow_log_level, secrets=cfg.secret_values_for_redaction())

    store: StateStore
    if store_override is not None:
        store = store_override
    elif cfg.effective_store_backend == "postgres":
        schema_file = Path(__file__).resolve().parents[2] / "sql" / "schema.sql"
        store = PostgresStateStore(cfg.veriflow_database_url, schema_path=schema_file)
    else:
        store = SQLiteStateStore(cfg.veriflow_sqlite_path)

    queue: TaskQueue
    if queue_override is not None:
        queue = queue_override
    elif cfg.effective_queue_backend == "redis":
        queue = RedisTaskQueue(cfg.veriflow_redis_url)
    else:
        queue = InMemoryTaskQueue()

    sandbox: SandboxBackend
    if sandbox_override is not None:
        sandbox = sandbox_override
    elif cfg.effective_sandbox_backend == "docker":
        sandbox = DockerSandboxPool(cfg, warm_pool=True)
    else:
        sandbox = LocalSubprocessSandbox(default_timeout_sec=cfg.veriflow_sandbox_timeout_sec)

    llm: LLMProvider | None = llm_override
    if llm is None and cfg.resolve_openai_api_key() is not None:
        llm = (
            OpenAICompatibleLLMClient(cfg, max_retries=1, allow_fallback=False)
            if batch_budget
            else OpenAICompatibleLLMClient(cfg)
        )

    embedding: EmbeddingProvider | None = None
    if cfg.resolve_openai_api_key() is not None:
        embedding = OpenAIEmbeddingClient(cfg)

    reranker: RerankProvider | None = None
    if cfg.resolve_rerank_api_key() is not None and cfg.rerank_url:
        reranker = HttpRerankClient(cfg)

    retriever = HybridExperienceRetriever(
        store=store, embedding=embedding, reranker=reranker, budget=batch_budget
    )
    harness = (
        HarnessEngine(
            settings=cfg,
            store=store,
            sandbox=sandbox,
            llm=llm,
            worker_id=worker_id,
            batch_budget=batch_budget,
            catalog=catalog,
        )
        if llm is not None
        else None
    )
    eval_runner = (
        EvalRunner(settings=cfg, store=store, harness=harness, retriever=retriever, catalog=catalog)
        if harness is not None
        else None
    )
    return RuntimeContainer(
        settings=cfg,
        catalog=catalog,
        store=store,
        queue=queue,
        sandbox=sandbox,
        llm=llm,
        embedding=embedding,
        reranker=reranker,
        retriever=retriever,
        harness=harness,
        eval_runner=eval_runner,
    )
