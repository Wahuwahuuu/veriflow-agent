"""Frozen, paired EVOLUTION experiment. Run preflight, then remaining, or report offline."""

from __future__ import annotations

import argparse
import asyncio
import fcntl
import hashlib
import json
import os
import re
import socket
from pathlib import Path
from typing import Any

import httpx
import uvicorn
from fastapi import Request, Response

from veriflow.api.app import create_app
from veriflow.config import Settings
from veriflow.eval.catalog import MANIFEST_SHA256, SHARD_SHA256, SIZE, TaskCatalog, evolution_ids
from veriflow.eval.dataset import PARQUET_SHA256, REVISION
from veriflow.eval.report import audit_arm, compare, markdown, require
from veriflow.llm.budget import BatchBudget, BatchBudgetExhausted, request_cost_bound
from veriflow.llm.client import OpenAICompatibleLLMClient
from veriflow.llm.prompts import (
    SELFTEST_MAX_TOKENS,
    build_initial_codegen_messages,
    build_selftest_messages,
)
from veriflow.runtime import RuntimeContainer, build_runtime
from veriflow.sandbox.docker_cli import run_cli
from veriflow.sandbox.docker_pool import DockerSandboxPool
from veriflow.schemas import BenchmarkTask, DatasetSplit, RunMode, RunRecord

OUT = Path("outputs/m4")
MODES = (RunMode.ZERO_SHOT, RunMode.HARNESS)
MODEL = "qwen-plus"
MAX_CALLS, MAX_USD = 294, 1.12
PILOT = 2


def write_atomic(path: Path, text: str) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def policy_hash() -> str:
    root = Path(__file__).resolve().parents[1] / "src" / "veriflow"
    digest = hashlib.sha256()
    for pattern in (
        "context/*.py",
        "harness/*.py",
        "llm/*.py",
        "sandbox/*.py",
        "eval/blind_verify.py",
        "eval/runner.py",
        "eval/catalog.py",
    ):
        for path in sorted(root.glob(pattern)):
            digest.update(path.relative_to(root).as_posix().encode())
            digest.update(path.read_bytes())
    return digest.hexdigest()


async def image_id(tag: str) -> str:
    code, out, _, _ = await run_cli(
        ["image", "inspect", "--format", "{{.Id}}", tag], timeout_sec=15
    )
    require(
        code == 0 and bool(re.fullmatch(r"sha256:[0-9a-f]{64}", out.strip())),
        "Missing sandbox image",
    )
    return out.strip()


def config(ids: list[str], concurrency: int, cfg: Settings, image: str) -> dict[str, Any]:
    return {
        "dispatch": "experiment",
        "task_ids": ids,
        "split": "evolution",
        "revision": REVISION,
        "parquet_sha256": PARQUET_SHA256,
        "manifest_sha256": MANIFEST_SHA256,
        "projection_sha256": SHARD_SHA256,
        "policy_sha256": policy_hash(),
        "concurrency": concurrency,
        "model": MODEL,
        "modes": [m.value for m in MODES],
        "pilot": PILOT,
        "temperature": 0,
        "enable_thinking": False,
        "fallback": False,
        "sdk_retries": 0,
        "attempts": 1,
        "max_steps": cfg.veriflow_max_steps,
        "output_cap": 2048,
        "self_test_cap": SELFTEST_MAX_TOKENS,
        "max_task_tokens": cfg.veriflow_max_tokens_per_task,
        "max_task_usd": cfg.veriflow_max_cost_usd_per_task,
        "max_calls": MAX_CALLS,
        "max_usd": MAX_USD,
        "image_id": image,
        "pool_size": cfg.veriflow_sandbox_pool_size,
        "timeout": cfg.veriflow_sandbox_timeout_sec,
        "cpus": cfg.veriflow_sandbox_cpu_limit,
        "memory": cfg.veriflow_sandbox_memory_limit,
        "pids": cfg.veriflow_sandbox_pids_limit,
        "retrieval": False,
    }


def mandatory(runs: list[RunRecord], tasks: list[BenchmarkTask]) -> dict[str, float]:
    required = {}
    for run in runs:
        for task in tasks:
            key = f"{run.run_id}/{task.task_id}/0/"
            required[key + "generate"] = request_cost_bound(
                MODEL, build_initial_codegen_messages(task.instruct_prompt), 2048
            )
            if run.mode == RunMode.HARNESS:
                required[key + "self_test"] = request_cost_bound(
                    MODEL, build_selftest_messages(task.instruct_prompt), SELFTEST_MAX_TOKENS
                )
    return required


async def verify_viewer(rt: RuntimeContainer, arms: dict[str, Any]) -> None:
    """Exercise real loopback HTTP. Never expose a provider-backed POST endpoint."""
    app = create_app(runtime=rt)

    @app.middleware("http")
    async def read_only(request: Request, call_next: Any) -> Response:
        if request.method != "GET" or not request.url.path.startswith(("/ui", "/api/v1/runs")):
            return Response(status_code=405)
        return await call_next(request)

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(
            uvicorn.Config(
                app, lifespan="off", access_log=False, log_config=None, ws="none", loop="asyncio"
            )
        )
        serving = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(10):
                while not server.started:
                    if serving.done():
                        await serving
                        raise RuntimeError("Loopback startup failed")
                    await asyncio.sleep(0.01)
            url = f"http://127.0.0.1:{sock.getsockname()[1]}"
            async with httpx.AsyncClient(base_url=url, trust_env=False, timeout=30) as client:
                index = (await client.get("/ui")).raise_for_status().text
                for arm in arms.values():
                    rid = arm["run_id"]
                    page = (await client.get("/ui/runs/" + rid)).raise_for_status().text
                    rows = (
                        (await client.get("/api/v1/runs/" + rid + "/traces"))
                        .raise_for_status()
                        .json()
                    )
                    detail = (await client.get("/api/v1/runs/" + rid)).raise_for_status().json()
                    blind = [s for s in rows if s["phase"] == "blind_verify"]
                    allowed = {
                        "run_id",
                        "task_id",
                        "step_idx",
                        "phase",
                        "created_at",
                        "passed",
                        "exit_code",
                        "error_category",
                        "sandbox_ms",
                    }
                    require(
                        all(
                            not value
                            for s in blind
                            for key, value in s.items()
                            if key not in allowed
                        ),
                        "Blind projection leaked data",
                    )
                    m = arm["metrics"]
                    require(
                        rid in index
                        and all(t["task_id"] in page for t in arm["tasks"])
                        and all(
                            label in page
                            for label in (
                                "Pass@1",
                                "Failure categories",
                                "Circuit stops",
                                "Diagnostic compression",
                                "P95 latency",
                            )
                        )
                        and len(detail["tasks"]) == len(arm["tasks"])
                        and len(rows) == arm["traces"] == page.count("<strong>Step ")
                        and page.count('<table class="diff">') == m["repairs"]
                        and len(blind) == m["completed"],
                        "Loopback trace mismatch",
                    )
                    print(
                        f"HTTP 200 /ui /ui/runs/{rid} detail+traces rows={len(rows)} blind={len(blind)} private_fields=0 diffs={m['repairs']}",
                        flush=True,
                    )
        finally:
            server.should_exit = True
            await serving


async def dispatch(
    rt: RuntimeContainer,
    runs: list[RunRecord],
    tasks: list[BenchmarkTask],
    budget: BatchBudget,
    concurrency: int,
) -> None:
    runner = rt.eval_runner
    if runner is None:
        raise RuntimeError("Missing provider")
    slots = asyncio.Semaphore(concurrency)
    errors: list[Exception] = []

    async def job(run: RunRecord, task: BenchmarkTask) -> None:
        async with slots:
            if errors:
                return
            try:
                rec = await runner.execute_one(run_id=run.run_id, task=task)
                require(
                    rec.final_passed is not None and rec.failure_category.value != "SANDBOX_ERROR",
                    "Unscored task or infrastructure failure",
                )
                print(
                    f"{run.mode.value} {task.task_id} {rec.status.value} "
                    f"steps={rec.current_step} tokens={rec.total_prompt_tokens + rec.total_completion_tokens} "
                    f"batch_calls={len(budget.charges)} held_or_settled_usd={budget.estimated_usd:.6f}",
                    flush=True,
                )
            except Exception as exc:
                errors.append(exc)
                budget.pause()

    # In-flight calls drain to their next checkpoint. The semaphore admits no new work after a stop.
    await asyncio.gather(*(job(run, task) for task in tasks for run in runs))
    if errors:
        for run in runs:
            current = await rt.store.get_run(run.run_id)
            if current and current.status != "completed":
                await rt.store.update_run(run.run_id, status="paused", metrics_json={})
        raise errors[0]


async def inspect_runs(
    rt: RuntimeContainer, runs: list[RunRecord], budget: BatchBudget
) -> dict[str, Any]:
    arms = {}
    for expected in runs:
        run = await rt.store.get_run(expected.run_id)
        if (
            run is None
            or run.mode != expected.mode
            or run.dataset_split != DatasetSplit.EVOLUTION
            or run.model_name != MODEL
            or run.rsi_version != expected.rsi_version
            or run.config_json != expected.config_json
        ):
            raise ValueError("Stored run differs from experiment configuration")
        arms[run.mode.value] = await audit_arm(rt.store, run, budget)
    totals = [arm["metrics"] for arm in arms.values()]
    require(
        sum(m["calls"] for m in totals) == len(budget.charges) <= MAX_CALLS
        and round(sum(m["estimated_usd"] for m in totals), 6) == budget.estimated_usd <= MAX_USD,
        "Ledger and checkpoints differ",
    )
    return arms


async def run_stage(run_id: str, stage: str, concurrency: int) -> None:
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}", run_id) or run_id == "review":
        raise ValueError("Invalid run ID")
    if stage not in ("preflight", "remaining", "report") or concurrency not in (2, 3, 4):
        raise ValueError("Invalid experiment parameters")
    root = OUT / run_id
    require(not root.is_symlink(), "Unsafe experiment path")
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (root / "run.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        await _run(root, stage, concurrency)


async def _run(root: Path, stage: str, concurrency: int) -> None:
    frozen, gate, ledger, db = (
        root / name for name in ("config.json", "preflight.json", "budget.db", "traces.db")
    )
    fresh = not frozen.exists()
    if fresh:
        require(
            stage == "preflight" and not any(p.exists() for p in (gate, ledger, db)),
            "Preflight required",
        )
    else:
        require(ledger.is_file() and db.is_file(), "Incomplete experiment files")
    if stage == "remaining":
        require(gate.is_file(), "Preflight required")

    cfg = Settings(
        _env_file=None,
        veriflow_mode="local",
        veriflow_store_backend="sqlite",
        veriflow_queue_backend="memory",
        veriflow_sandbox_backend="docker",
        veriflow_sqlite_path=db,
        veriflow_log_level="ERROR",
        openai_model=MODEL,
        reasoning_model=MODEL,
        veriflow_max_steps=4,
        veriflow_max_tokens_per_task=16000,
        veriflow_max_cost_usd_per_task=0.10,
        veriflow_enable_thinking_on_repair=False,
    )
    catalog = TaskCatalog()
    tasks = catalog.select(DatasetSplit.EVOLUTION)
    ids = [t.task_id for t in tasks]
    require(
        len(ids) == SIZE
        and ids == list(evolution_ids())
        and all(t.split == DatasetSplit.EVOLUTION for t in tasks),
        "Unexpected population",
    )
    old = json.loads(frozen.read_bytes()) if not fresh else {}
    active = stage != "report"
    image = await image_id(cfg.veriflow_sandbox_image) if active else old["image_id"]
    params = config(ids, concurrency, cfg, image)
    params["run_id"] = root.name
    if not fresh:
        require(old == params, "Experiment configuration mismatch")
    runs = [
        RunRecord(
            run_id=f"{root.name}-{m.value}",
            dataset_split=DatasetSplit.EVOLUTION,
            mode=m,
            model_name=MODEL,
            config_json=params,
        )
        for m in MODES
    ]
    budget = BatchBudget(
        ledger, max_calls=MAX_CALLS, max_usd=MAX_USD, mandatory=mandatory(runs, tasks)
    )
    # Run the inspected immutable image rather than resolving a mutable tag again.
    cfg.veriflow_sandbox_image = image
    provider = (
        OpenAICompatibleLLMClient(cfg, max_retries=1, allow_fallback=False, timeout_sec=120)
        if active
        else None
    )
    pool = DockerSandboxPool(cfg, warm_pool=True)
    rt = build_runtime(
        cfg, llm_override=provider, sandbox_override=pool, catalog=catalog, batch_budget=budget
    )
    try:
        await rt.store.init()
        if fresh:
            for run in runs:
                await rt.store.create_run(run)
            write_atomic(frozen, json.dumps(params, indent=2) + "\n")
        before = await inspect_runs(rt, runs, budget)
        if stage == "remaining":
            pilot = json.loads(gate.read_bytes())
            require(
                pilot["config"] == params
                and pilot["ui_verified"]
                and pilot["leaks"] == 0
                and all(
                    arm["tasks"][:PILOT] == pilot["arms"][mode]["tasks"]
                    and len(pilot["arms"][mode]["tasks"]) == PILOT
                    and all(t["passed"] is not None for t in arm["tasks"][:PILOT])
                    for mode, arm in before.items()
                ),
                "Invalid preflight evidence",
            )
        if stage == "preflight":
            require(
                all(all(t["task_id"] in ids[:PILOT] for t in a["tasks"]) for a in before.values()),
                "Preflight already closed",
            )
        if active:
            for arm in before.values():
                if arm["status"] == "paused":
                    await rt.store.update_run(arm["run_id"], status="running", metrics_json={})
            await pool.start()
            selected = tasks[:PILOT] if stage == "preflight" else tasks[PILOT:]
            await dispatch(rt, runs, selected, budget, concurrency)
        arms = await inspect_runs(rt, runs, budget)
        if active:
            n = PILOT if stage == "preflight" else SIZE
            require(
                all(
                    arm["metrics"]["completed"] == n
                    and [t["task_id"] for t in arm["tasks"]] == ids[:n]
                    and arm["status"] == ("completed" if n == SIZE else "running")
                    for arm in arms.values()
                ),
                "Incomplete stage",
            )
            if stage == "preflight":
                # Replay from the persisted checkpoints without any new reservations.
                assert rt.eval_runner is not None
                for task in tasks[:PILOT]:
                    for run in runs:
                        await rt.eval_runner.execute_one(run_id=run.run_id, task=task)
                require(arms == await inspect_runs(rt, runs, budget), "Replay changed accounting")
                print("checkpoint replay=4 incremental_calls=0", flush=True)
        await verify_viewer(rt, arms)
    finally:
        try:
            await pool.stop()
        finally:
            await rt.store.close()
            if provider is not None:
                await provider.aclose()

    leaks = await pool.remaining() if active else None
    require(not leaks, "Sandbox residue")
    report = {
        "run_id": root.name,
        "config": params,
        "arms": arms,
        "pairs": compare(arms),
        "calls": len(budget.charges),
        "estimated_usd": budget.estimated_usd,
        "leaks": leaks,
        "ui_verified": True,
    }
    payload = json.dumps(report, indent=2) + "\n"
    if stage == "preflight":
        write_atomic(gate, payload)
    write_atomic(root / "report.md", markdown(report))
    write_atomic(root / "report.json", payload)
    for mode, arm in arms.items():
        print(mode, json.dumps(arm["metrics"]), flush=True)
    print(
        f"stage={stage} calls={report['calls']} estimated_usd={budget.estimated_usd:.6f} "
        f"leaks={leaks} ui_verified=True",
        flush=True,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--concurrency", type=int, choices=(2, 3, 4), default=2)
    parser.add_argument("--stage", choices=("preflight", "remaining", "report"), required=True)
    args = parser.parse_args()
    os.umask(0o077)
    asyncio.run(run_stage(args.run_id, args.stage, args.concurrency))


if __name__ == "__main__":
    try:
        main()
    except BatchBudgetExhausted as exc:
        raise SystemExit(f"Batch paused ({exc})") from None
    except Exception as exc:
        # No provider/SQL exception payloads or task bodies in operational logs.
        tb = exc.__traceback__
        while tb and tb.tb_next:
            tb = tb.tb_next
        location = f"{tb.tb_frame.f_code.co_name}:{tb.tb_lineno}" if tb else "unknown"
        raise SystemExit(f"Experiment halted ({type(exc).__name__} in {location})") from None
