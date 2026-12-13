"""One approved M5-A experiment. This executable has no blind-split entry point."""

from __future__ import annotations

import argparse
import asyncio
import fcntl
import json
import os
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo

from veriflow.config import Settings
from veriflow.eval.catalog import TaskCatalog
from veriflow.eval.report import require
from veriflow.llm.budget import M5_LIMITS, BatchBudget
from veriflow.protocols import MeteredEmbedding, MeteredReranker
from veriflow.rsi.artifacts import verify_previous
from veriflow.rsi.cycle import distill, run_cohort
from veriflow.rsi.plan import IMAGE, ROOT, SCHEMA, Plan, dump
from veriflow.runtime import build_runtime
from veriflow.sandbox.docker_cli import run_cli
from veriflow.sandbox.docker_pool import DockerSandboxPool
from veriflow.store.compose import verify_compose
from veriflow.store.postgres_store import PostgresStateStore

STAGES = tuple(M5_LIMITS)


def isolated_store(url: str, stage: str) -> PostgresStateStore:
    with psycopg.connect(url) as connection:
        exists = connection.execute(
            "SELECT 1 FROM pg_namespace WHERE nspname=%s", (SCHEMA,)
        ).fetchone()
        if not exists:
            require(
                stage == "distill" and not (ROOT / "distill.db").exists(), "Missing research schema"
            )
            connection.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(SCHEMA)))
        else:
            require((ROOT / "distill.db").is_file(), "Pre-existing experiment without ledger")
    dsn = make_conninfo(url, options=f"-csearch_path={SCHEMA},public")
    with psycopg.connect(dsn) as connection:
        connection.read_only = True
        require(
            connection.execute("SELECT current_schema()").fetchone() == (SCHEMA,),
            "Isolation failure",
        )
    return PostgresStateStore(dsn, schema_path=Path("sql/schema.sql"))


async def execute(stage: str) -> None:
    verify_previous(ROOT.parent / "m5a-v1")
    catalog = TaskCatalog(cycle=True)
    plan = Plan.load(catalog)
    config = plan.config()
    frozen = ROOT / "plan.json"
    cfg = Settings(  # type: ignore[call-arg]
        _env_file=None,
        veriflow_mode="local",
        veriflow_store_backend="postgres",
        veriflow_queue_backend="memory",
        veriflow_sandbox_backend="docker",
        veriflow_log_level="ERROR",
        openai_model="qwen-plus",
        reasoning_model="qwen-plus",
        judge_model="qwen-max",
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
    code, out, _, _ = await run_cli(
        ["image", "inspect", "--format", "{{.Id}}", IMAGE], timeout_sec=15
    )
    require(code == 0 and out.strip() == IMAGE, "Sandbox image drift")
    host = verify_compose()
    if frozen.exists():
        require(json.loads(frozen.read_bytes()) == config, "Frozen policy or population mismatch")
    if stage == "plan":
        require(not any(ROOT.glob("*.db")), "Experiment has already started")
        if not frozen.exists():
            dump(frozen, config)
        print(
            "M5-A DRY RUN",
            len(plan.evidence),
            "sources",
            len(plan.anchors),
            "anchors, overlap=0 provider_calls=0 suites=",
            catalog.verified_suites,
        )
        print("Execution policy", plan.policy)
        print(json.dumps(config["budgets"], sort_keys=True))
        print("M5-A v2 verified prior usage 198 calls, 0.107014 estimated USD")
        print("M5-A v2 max_calls=422 max_estimated_usd=1.792986, combined 620 / 1.90")
        return
    require(
        frozen.is_file() and not (ROOT / "gate.json").exists(), "Dry run required or cycle closed"
    )
    receipts = []
    for previous in STAGES[: STAGES.index(stage)]:
        require((ROOT / (previous + ".db")).is_file(), "Missing ledger")
        receipt = json.loads((ROOT / (previous + ".json")).read_bytes())
        old = BatchBudget.for_stage(ROOT, previous, plan.mandatory(previous))
        require(
            receipt["policy"] == plan.policy
            and receipt["ledger"]["calls"] == len(old.charges)
            and receipt["ledger"]["estimated_usd"] == old.estimated_usd,
            "Previous stage mismatch",
        )
        receipts.append(receipt)
    if stage == "gate":
        require(
            receipts[-1]["active_count"] > 0 and bool(receipts[-1]["digest"]), "No eligible version"
        )
    result = ROOT / (stage + ".json")
    require(not result.exists(), "Closed stage")
    if not cfg.resolve_openai_api_key() or not cfg.resolve_rerank_api_key() or not cfg.rerank_url:
        raise RuntimeError("Missing provider configuration")
    db = isolated_store(host.veriflow_database_url, stage)
    budget = BatchBudget.for_stage(ROOT, stage, plan.mandatory(stage))
    used = sum(r["ledger"]["calls"] for r in receipts)
    require(used + budget.max_calls <= config["total_calls"], "Cumulative call allowance exceeded")
    require(
        round(sum(r["ledger"]["estimated_usd"] for r in receipts) + budget.max_usd, 6)
        <= config["total_usd"],
        "Cumulative USD allowance exceeded",
    )
    pool = DockerSandboxPool(cfg, warm_pool=True)
    runtime = build_runtime(
        cfg, store_override=db, sandbox_override=pool, catalog=catalog, batch_budget=budget
    )
    try:
        if (
            not runtime.llm
            or not isinstance(runtime.embedding, MeteredEmbedding)
            or not isinstance(runtime.reranker, MeteredReranker)
        ):
            raise RuntimeError("Missing providers")
        await db.init()
        if stage == "distill":
            report = await distill(plan, db, runtime.llm, runtime.embedding, budget, ROOT)
        else:
            await pool.start()
            report = await run_cohort(plan, runtime, stage, budget, receipts[-1]["digest"], ROOT)
    finally:
        await runtime.shutdown()
    leaks = await pool.remaining()
    require(leaks == 0, "Managed containers remain")
    report.update(
        policy=plan.policy,
        effective_call_limit=budget.max_calls,
        cumulative_calls=used + len(budget.charges),
        managed_remaining=leaks,
        suite_reads_this_invocation=catalog.verified_suites,
    )
    dump(result, report)
    print("completed", stage, "ledger", json.dumps(report["ledger"], sort_keys=True))
    print("EVOLUTION suite requests", catalog.verified_suites, "managed_remaining", leaks)
    if stage == "gate":
        print(json.dumps(report["verdict"], sort_keys=True))
        print("M5-A closed. No subsequent experiment scheduled.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage", choices=("plan", *STAGES), required=True)
    args = parser.parse_args()
    os.umask(0o077)
    if ROOT.is_symlink():
        raise ValueError("Unsafe root")
    ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (ROOT / "stage.lock").open("a") as f:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            asyncio.run(execute(args.stage))
        except Exception as exc:
            # Provider and database exceptions can contain raw request bodies or DSNs.
            import traceback

            frames = traceback.extract_tb(exc.__traceback__)
            origin = [
                f"{Path(f.filename).name}@{f.lineno}"
                for f in frames
                if "veriflow" in f.filename or "run_rsi_cycle" in f.filename
            ]
            print(
                "PAUSED",
                args.stage,
                type(exc).__name__,
                getattr(exc, "status_code", None),
                origin[-6:],
                flush=True,
            )
            raise SystemExit(1) from None


if __name__ == "__main__":
    main()
