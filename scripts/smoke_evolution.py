"""Serial M2.1 experiment. Two fixed preflight pairs must pass the audit before eight more."""

from __future__ import annotations

import argparse
import asyncio
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path

import httpx

from veriflow.api.app import create_app
from veriflow.config import Settings
from veriflow.context.compressor import diagnostic_stats
from veriflow.context.sanitizer import wrap_untrusted_output
from veriflow.context.selftest import check_self_test
from veriflow.eval.dataset import REVISION, _download_parquet
from veriflow.llm.budget import BatchBudget, estimate_cost_usd, estimated_request_tokens
from veriflow.llm.client import OpenAICompatibleLLMClient
from veriflow.llm.prompts import (
    SELFTEST_MAX_TOKENS,
    build_initial_codegen_messages,
    build_selftest_messages,
)
from veriflow.runtime import RuntimeContainer, build_runtime
from veriflow.sandbox.docker_pool import DockerSandboxPool
from veriflow.schemas import BenchmarkTask, DatasetSplit, FailureCategory, RunMode, StepPhase

MANIFEST = Path("data/bcb_hard_manifest.json")
DIGEST = "befa8fea23f7351cd1f3f86d0671bd22e37cb7a32fc3755821b01166c60120db"
SEED = "veriflow-m2-smoke-v1"
QUOTAS = {"bs4": 1, "matplotlib": 3, "numpy": 1, "pandas": 1, "requests": 1, "stdlib": 3}
MODES = (RunMode.ZERO_SHOT, RunMode.HARNESS)
OUT = Path("outputs/m2/smoke-v2")
ENTRY_POINT = "task_func"


def require(ok: bool, reason: str) -> None:
    if not ok:
        raise RuntimeError(reason)


def selection() -> dict[str, list[str]]:
    data = MANIFEST.read_bytes()
    require(hashlib.sha256(data).hexdigest() == DIGEST, "Manifest digest mismatch")
    manifest = json.loads(data)
    require(manifest["revision"] == REVISION, "Unexpected data revision")
    chosen = {}
    for lib, quota in QUOTAS.items():
        rows = [r for r in manifest["evolution"] if r["primary_lib"] == lib]
        rows.sort(key=lambda r: hashlib.sha256(f"{SEED}:{r['task_id']}".encode()).digest())
        for row in rows[:quota]:
            chosen[row["task_id"]] = row["libs"]
    blocked = {r["task_id"] for r in manifest["held_out"] + manifest["reserve"]}
    require(len(chosen) == 10 and not blocked.intersection(chosen), "Invalid split")
    return chosen


def run_id(stage: str, mode: RunMode) -> str:
    return f"m2-v2-{stage}-{mode.value}"


def load_slice(stage: str) -> tuple[list[BenchmarkTask], dict[str, str]]:
    import pyarrow.parquet as pq

    chosen = selection()
    ids = list(chosen)
    current = ids[:2] if stage == "preflight" else ids[2:]
    data = _download_parquet()

    # Only public specifications are needed to reserve the future mandatory calls.
    def read(columns: list[str], selected: list[str]) -> dict[str, dict[str, str]]:
        table = pq.read_table(
            io.BytesIO(data),
            columns=["task_id", *columns],
            filters=[("task_id", "in", selected)],
            use_threads=False,
        )
        rows = {r["task_id"]: r for r in table.to_pylist()}
        require(set(rows) == set(selected) and len(rows) == len(table), "Incomplete dataset slice")
        return rows

    public = read(["instruct_prompt", "entry_point"], ids)
    require(
        all(row["entry_point"] == ENTRY_POINT for row in public.values()), "Entry point mismatch"
    )
    suites = read(["test"], current)
    specs = {tid: public[tid]["instruct_prompt"] for tid in ids}
    tasks = [
        BenchmarkTask(
            task_id=tid,
            split=DatasetSplit.EVOLUTION,
            libs=chosen[tid],
            instruct_prompt=specs[tid],
            entry_point=public[tid]["entry_point"],
            hidden_test=suites[tid]["test"],
        )
        for tid in current
    ]
    return tasks, specs


def mandatory_calls(specs: dict[str, str], settings: Settings) -> dict[str, float]:
    estimates = {}
    for i, (tid, prompt) in enumerate(specs.items()):
        stage = "preflight" if i < 2 else "remaining"
        for mode in MODES:
            prefix = f"{run_id(stage, mode)}/{tid}/0/"
            gen = estimated_request_tokens(build_initial_codegen_messages(prompt), 0)
            estimates[prefix + StepPhase.GENERATE.value] = estimate_cost_usd(
                settings.openai_model, gen, 2048
            )
            if mode == RunMode.HARNESS:
                test = estimated_request_tokens(build_selftest_messages(prompt), 0)
                estimates[prefix + StepPhase.SELF_TEST.value] = estimate_cost_usd(
                    settings.openai_model, test, SELFTEST_MAX_TOKENS
                )
    return estimates


async def audit_run(
    rt: RuntimeContainer, budget: BatchBudget, rid: str, ids: list[str]
) -> dict[str, object]:
    records = await rt.store.list_tasks(rid)
    traces = await rt.store.list_steps(rid)
    require(sorted(t.task_id for t in records) == sorted(ids), "Wrong tasks")
    charges = [c for c in budget.charges if c.key.startswith(rid + "/")]
    require(
        sum(t.total_prompt_tokens for t in records) == sum(c.prompt_tokens or 0 for c in charges)
        and sum(t.total_completion_tokens for t in records)
        == sum(c.completion_tokens or 0 for c in charges)
        and round(sum(t.total_cost_usd for t in records), 6)
        == round(sum(c.estimated_cost_usd or 0 for c in charges), 6),
        "Usage ledger mismatch",
    )
    require(
        all(
            not c.fallback
            and not c.thinking
            and c.prompt_tokens
            and c.model == rt.settings.openai_model
            for c in charges
        ),
        "Model or usage mismatch",
    )
    require(len(charges) == sum(bool(t.prompt_tokens) for t in traces), "Unaccounted call")
    failures = []
    suites = 0
    top_level_defs = 0
    for t in traces:
        require(t.error_category != FailureCategory.SANDBOX_ERROR, "Sandbox infrastructure failure")
        if t.phase == StepPhase.SELF_TEST and t.step_idx == 0:
            checked = check_self_test(t.code_snapshot, ENTRY_POINT)
            top_level_defs += checked.removed_defs
            suites += int(bool(checked.code))
            require(
                checked.code == t.code_snapshot and not checked.removed_imports,
                "Unsafe suite checkpoint",
            )
        if t.phase == StepPhase.SELF_TEST and t.step_idx > 0 and not t.passed:
            wrapped, flagged = wrap_untrusted_output(t.stderr_compact, raw_text=t.stderr_raw)
            failures.append(
                dict(
                    task_id=t.task_id,
                    step=t.step_idx,
                    category=t.error_category.value,
                    injection_suspected=flagged,
                    **diagnostic_stats(t.stderr_raw, t.stderr_compact, wrapped),
                )
            )
        if t.phase == StepPhase.BLIND_VERIFY:
            require(
                not (t.stderr_raw or t.stderr_compact or t.code_snapshot),
                "Blind trace not sanitized",
            )

    require(top_level_defs == 0, "Shadowed candidate entry point")
    transport = httpx.ASGITransport(app=create_app(runtime=rt))
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as ui:
        index = (await ui.get("/ui")).raise_for_status().text
        page = (await ui.get("/ui/runs/" + rid)).raise_for_status().text
        public = (await ui.get(f"/api/v1/runs/{rid}/traces")).raise_for_status().json()
    require(
        rid in index
        and all(tid in page for tid in ids)
        and len(public) == len(traces)
        and page.count("<strong>Step ") == len(traces)
        and page.count("— repair</strong>") == sum(t.phase == StepPhase.REPAIR for t in traces)
        and all(
            not row["stderr_raw"] and not row["stderr_compact"] and not row["error_signature"]
            for row in public
            if row["phase"] == "blind_verify"
        ),
        "Trace view mismatch",
    )
    rows = []
    for rec in records:
        steps = [t for t in traces if t.task_id == rec.task_id]
        blind = [t for t in steps if t.phase == StepPhase.BLIND_VERIFY]
        require(
            len(blind) == 1
            and blind[0].passed == rec.final_passed
            and rec.status.value == ("SUCCEEDED" if rec.final_passed else "FAILED"),
            "Blind result mismatch",
        )
        if rid == run_id("preflight", RunMode.HARNESS):
            require(
                rec.current_step > 0 and rec.circuit_reason != "invalid_self_test",
                "Preflight did not execute a valid test suite",
            )
        rows.append(
            {
                "id": rec.task_id,
                "passed": rec.final_passed,
                "category": rec.failure_category.value,
                "reason": rec.circuit_reason.partition(":")[0] if rec.circuit_reason else None,
                "tests": rec.current_step,
                "repairs": sum(s.phase == StepPhase.REPAIR for s in steps),
                "prompt": rec.total_prompt_tokens,
                "completion": rec.total_completion_tokens,
                "estimated_usd": rec.total_cost_usd,
                "ms": rec.total_latency_ms,
            }
        )
    return {
        "run_id": rid,
        "calls": len(charges),
        "ui_verified": True,
        "traces": len(traces),
        "tasks": rows,
        "valid_suites": suites,
        "top_level_defs": top_level_defs,
        "failed_self_tests": failures,
    }


async def run_stage(stage: str) -> None:
    pilot = OUT / "preflight.json"
    ledger = OUT / "charges.json"
    if stage == "remaining":
        require(pilot.is_file() and ledger.is_file(), "Preflight required")
        prior = json.loads(pilot.read_bytes())
        require(
            prior["manifest_sha256"] == DIGEST
            and prior["stage"] == "preflight"
            and prior["leaked_containers"] == 0
            and len(prior["runs"]) == 2
            and all(row["ui_verified"] and len(row["tasks"]) == 2 for row in prior["runs"]),
            "Preflight has not passed",
        )

    settings = Settings(  # type: ignore[call-arg]  # BaseSettings accepts _env_file at runtime
        _env_file=None,
        veriflow_mode="local",
        veriflow_store_backend="sqlite",
        veriflow_queue_backend="memory",
        veriflow_sandbox_backend="docker",
        veriflow_sqlite_path=OUT / "traces.db",
        veriflow_max_steps=4,
        veriflow_max_tokens_per_task=16000,
        veriflow_max_cost_usd_per_task=0.10,
        veriflow_enable_thinking_on_repair=False,
    )
    require(
        settings.openai_model == settings.reasoning_model == "qwen-plus",
        "Unexpected model configuration",
    )
    tasks, specs = load_slice(stage)
    budget = BatchBudget(
        ledger, max_calls=50, max_usd=0.50, mandatory=mandatory_calls(specs, settings)
    )
    provider = OpenAICompatibleLLMClient(settings, max_retries=1, allow_fallback=False)
    pool = DockerSandboxPool(settings, warm_pool=True)
    rt = build_runtime(settings, sandbox_override=pool, llm_override=provider, batch_budget=budget)
    audits = []
    try:
        await rt.startup()
        assert rt.eval_runner is not None
        if stage == "remaining":
            for mode in MODES:
                await audit_run(rt, budget, run_id("preflight", mode), list(specs)[:2])
        for mode in MODES:
            rid = run_id(stage, mode)
            summary = await rt.eval_runner.execute_batch(
                tasks=tasks,
                mode=mode,
                run_id=rid,
                dataset_split=DatasetSplit.EVOLUTION,
                max_steps=4,
            )
            audit = await audit_run(rt, budget, rid, [t.task_id for t in tasks])
            audits.append(audit)
            print(
                json.dumps(
                    {
                        "run": rid,
                        "pass_rate": summary.pass_rate,
                        "calls": audit["calls"],
                        "tokens": summary.total_tokens,
                        "estimated_usd": summary.total_cost_usd,
                        "traces": audit["traces"],
                        "valid_suites": audit["valid_suites"],
                        "top_level_defs": audit["top_level_defs"],
                        "ui_verified": True,
                    }
                ),
                flush=True,
            )
    finally:
        try:
            await rt.shutdown()
        finally:
            await provider.aclose()
    leaks = await pool.remaining()
    require(
        leaks == 0 and len(budget.charges) <= 50 and budget.estimated_usd <= 0.50,
        "Final gate failed",
    )
    totals = {
        "stage": stage,
        "manifest_sha256": DIGEST,
        "leaked_containers": leaks,
        "cumulative_calls": len(budget.charges),
        "cumulative_estimated_usd": budget.estimated_usd,
    }
    (OUT / f"{stage}.json").write_text(json.dumps({**totals, "runs": audits}, indent=2) + "\n")
    print(json.dumps(totals), flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage", choices=["preflight", "remaining"], required=True)
    args = parser.parse_args()
    os.umask(0o077)
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "run.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        asyncio.run(run_stage(args.stage))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        # Never print provider messages, request bodies or private suite data.
        raise SystemExit(f"Smoke halted ({type(exc).__name__})") from None
