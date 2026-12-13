"""Pre-register, prepare, preflight and execute the single M5-B blind cohort, in order."""

from __future__ import annotations

import argparse
import asyncio
import fcntl
import json
import logging
import os
import traceback
from pathlib import Path
from typing import Any

from veriflow.config import Settings
from veriflow.eval.blind_bank import ShadowBank
from veriflow.eval.blind_batch import BlindCheckpoints, dispatch, register, release
from veriflow.eval.blind_plan import (
    ANCHOR,
    ARMS,
    CALLS,
    ROOT,
    SIZE,
    USD,
    BlindCatalog,
    check_file,
    digest,
    membership,
    project,
    registration,
    runs,
    sha,
)
from veriflow.eval.blind_retrieval import Banks, mandatory, selections
from veriflow.eval.dataset import _download_parquet
from veriflow.eval.report import require
from veriflow.llm.budget import BatchBudget
from veriflow.protocols import MeteredEmbedding, MeteredReranker
from veriflow.rsi.artifacts import dump
from veriflow.rsi.plan import IMAGE
from veriflow.runtime import build_runtime
from veriflow.sandbox.docker_cli import run_cli
from veriflow.sandbox.docker_pool import DockerSandboxPool
from veriflow.schemas import BenchmarkTask, DatasetSplit
from veriflow.store.compose import verify_compose


def settings() -> Settings:
    return Settings(  # type: ignore[call-arg]
        _env_file=None,
        veriflow_mode="local",
        veriflow_store_backend="sqlite",
        veriflow_queue_backend="memory",
        veriflow_sqlite_path=ROOT / "checkpoints.db",
        veriflow_sandbox_backend="docker",
        veriflow_log_level="CRITICAL",
        openai_model="qwen-plus",
        reasoning_model="qwen-plus",
        embedding_model="text-embedding-v4",
        rerank_model="qwen3-rerank",
        veriflow_max_steps=4,
        veriflow_max_tokens_per_task=16000,
        veriflow_max_cost_usd_per_task=0.10,
        veriflow_enable_thinking_on_repair=False,
        veriflow_sandbox_pool_size=4,
        veriflow_sandbox_cpu_limit=1.0,
        veriflow_sandbox_timeout_sec=15,
        veriflow_sandbox_memory_limit="512m",
        veriflow_sandbox_pids_limit=64,
        veriflow_sandbox_image=IMAGE,
    )


def projection(policy: str, ids: dict[str, list[str]]) -> dict[str, Any]:
    public = ROOT / "shard" / "public.json"
    require(public.is_file() and not public.is_symlink(), "Missing projection")
    return dict(
        policy=policy,
        public_sha256=sha(public.read_bytes()),
        population_sha256=digest(list(ids.items())),
        count=len(ids),
    )


async def run(
    catalog: BlindCatalog,
    tasks: list[BenchmarkTask],
    policy: str,
    protected: dict[str, float],
    bank: ShadowBank,
    banks: Banks,
) -> None:
    cfg = settings()
    ledger = ROOT / "ledger.db"
    started = ROOT / "started.json"
    bound = dict(policy=policy, protected=digest(protected))
    if started.exists():
        check_file(started, bound)
        require(
            ledger.is_file() and cfg.veriflow_sqlite_path.is_file(),
            "Cannot recreate missing history",
        )
    budget = BatchBudget(ledger, max_calls=CALLS, max_usd=USD, mandatory=protected)
    db = BlindCheckpoints(cfg.veriflow_sqlite_path)
    await db.init()
    try:
        closed = await db.released()
        if closed:
            require(closed["policy_sha256"] == policy, "Invalid committed report")
            dump(ROOT / "summary.json", closed)
            return
        await register(db, runs(tasks, policy), budget)
        if not started.exists():
            require(not budget.charges, "Pre-existing usage")
            dump(started, bound)
        pool = DockerSandboxPool(cfg, warm_pool=True)
        rt = build_runtime(
            cfg, store_override=db, sandbox_override=pool, batch_budget=budget, catalog=catalog
        )
        try:
            if (
                not rt.harness
                or not isinstance(rt.embedding, MeteredEmbedding)
                or not isinstance(rt.reranker, MeteredReranker)
            ):
                raise RuntimeError("Missing metered clients")
            picked, stats = await selections(
                ROOT, tasks, bank, banks, rt.embedding, rt.reranker, budget, policy
            )
            print(
                f"HEALTH retrieval_ready=1 calls={len(budget.charges)} settled_usd={budget.estimated_usd:.6f}",
                flush=True,
            )
            await pool.start()
            await dispatch(db, rt.harness, tasks, picked, budget, policy)
        finally:
            await rt.shutdown()
        require(await pool.remaining() == 0, "Leaked sandbox")
        await bank.verify_readonly()
        check_file(ROOT / "registration.json", registration())
        await db.init()
        report = await release(db, tasks, budget, stats, policy)
        dump(ROOT / "summary.json", report)
        print(
            f"CLOSED executions={len(tasks) * len(ARMS)} settled={len(budget.charges)} estimated_usd={budget.estimated_usd:.6f} managed_remaining=0",
            flush=True,
        )
    finally:
        await db.close()


async def execute(stage: str) -> None:
    require(not (ROOT / "summary.json").exists(), "Cohort already closed")
    config = registration()
    frozen = ROOT / "registration.json"
    require(stage == "freeze" or frozen.exists(), "Pre-registration required")
    if stage != "freeze":
        check_file(frozen, config)
    code, out, _, _ = await run_cli(
        ["image", "inspect", "--format", "{{.Id}}", IMAGE], timeout_sec=15
    )
    require(code == 0 and out.strip() == IMAGE, "Image changed")
    bank = ShadowBank(verify_compose().veriflow_database_url)
    await bank.init()
    try:
        banks = await bank.verify_readonly()
        if stage == "freeze":
            require(
                {f.name for f in ROOT.iterdir()} == {"stage.lock"}, "Registration already started"
            )
            dump(frozen, config)
            print(
                "REGISTERED anchor",
                ANCHOR,
                "policy",
                digest(config),
                "arms=4 tasks=49 provider_calls=0 suites=0",
            )
            return
        ids = membership()
        require(
            not set(ids).intersection(r.source_task_id for m in banks.values() for r in m.values()),
            "Source overlap",
        )
        shard = ROOT / "shard"
        receipt = ROOT / "projection.json"
        if stage == "prepare":
            require(
                not receipt.exists() and not shard.exists() and not (ROOT / "ledger.db").exists(),
                "Existing shard or experiment",
            )
            project(_download_parquet(), shard, ids)
            dump(receipt, projection(digest(config), ids))
            print(
                "PREPARED held_out=49 overlap=0 reference_solutions=0 provider_calls=0 decoded_suites=0"
            )
            return
        spec = projection(digest(config), ids)
        check_file(receipt, spec)
        catalog = BlindCatalog(shard, ids, spec["public_sha256"])
        tasks = catalog.select(DatasetSplit.HELD_OUT)
        protected = mandatory(tasks)
        preflight = dict(
            projection=spec,
            protected_sha256=digest(protected),
            mandatory_calls=len(protected),
            protected_usd=round(sum(protected.values()), 6),
            maximum_calls=len(protected) + 9 * len(tasks),
            limit_calls=CALLS,
            limit_usd=USD,
        )
        require(
            len(tasks) == SIZE
            and preflight["mandatory_calls"] == 397
            and preflight["maximum_calls"] == 838
            and not catalog.verified_suites,
            "Unexpected reservation",
        )
        path = ROOT / "preflight.json"
        if stage == "plan":
            require(
                not path.exists()
                and not (ROOT / "ledger.db").exists()
                and not (ROOT / "started.json").exists(),
                "Preflight already performed",
            )
            dump(path, preflight)
            print("DRY RUN provider_calls=0 suites=0", json.dumps(preflight, sort_keys=True))
            return
        check_file(path, preflight)
        require(stage == "run", "Unknown stage")
        await run(catalog, tasks, digest(preflight), protected, bank, banks)
    finally:
        await bank.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage", choices=("freeze", "prepare", "plan", "run"), required=True)
    stage = parser.parse_args().stage
    os.umask(0o077)
    logging.disable(logging.CRITICAL)
    try:
        require(not ROOT.is_symlink(), "Unsafe root")
        ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
        require(
            ROOT.stat().st_mode & 0o077 == 0 and not any(p.is_symlink() for p in ROOT.rglob("*")),
            "Unsafe private output",
        )
        with (ROOT / "stage.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            asyncio.run(execute(stage))
    except Exception as error:
        # Without exception messages, request bodies, paths, task names, scores or candidate code.
        frames = [
            f"{Path(f.filename).name}@{f.lineno}"
            for f in traceback.extract_tb(error.__traceback__)
            if "veriflow" in f.filename or "run_blind" in f.filename
        ]
        print(
            "PAUSED",
            stage,
            type(error).__name__,
            getattr(error, "status_code", None),
            frames[-6:],
            flush=True,
        )
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
