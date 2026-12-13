"""Command-line interface for VeriFlow Agent (`veriflow serve|worker|smoke`)."""

from __future__ import annotations

import asyncio
import json

import typer
import uvicorn

from veriflow.api.app import create_app
from veriflow.eval.dataset import get_builtin_smoke_tasks
from veriflow.runtime import build_runtime
from veriflow.schemas import DatasetSplit, LLMResponse, LLMUsage, RunMode
from veriflow.worker.main import run_worker_loop

app = typer.Typer(name="veriflow", help="VeriFlow Agent production harness CLI.")


class _OfflineCanonicalLLM:
    """Deterministic local stub used when `--offline` smoke mode is requested."""

    def __init__(self, solution_map: dict[str, str]):
        self._solutions = solution_map

    async def complete(
        self,
        messages: list[dict[str, str]],
        *,
        model: str | None = None,
        temperature: float = 0.0,
        max_tokens: int = 2048,
        enable_thinking: bool = False,
    ) -> LLMResponse:
        user_text = messages[-1]["content"]
        if "unittest" in messages[0]["content"].lower():
            code = (
                "```python\n"
                "import unittest\n"
                "class SmokeSelfTest(unittest.TestCase):\n"
                "    def test_callable(self):\n"
                "        self.assertTrue(callable(task_func))\n"
                "```"
            )
            return LLMResponse(
                content=code,
                model=model or "offline-stub",
                usage=LLMUsage(prompt_tokens=20, completion_tokens=30, total_tokens=50),
            )
        for prompt_key, sol in self._solutions.items():
            if prompt_key in user_text:
                return LLMResponse(
                    content=f"```python\n{sol}\n```",
                    model=model or "offline-stub",
                    usage=LLMUsage(prompt_tokens=40, completion_tokens=60, total_tokens=100),
                )
        return LLMResponse(
            content="```python\ndef task_func(*a, **kw):\n    return None\n```",
            model="offline-stub",
        )


@app.command()
def serve(host: str = "127.0.0.1", port: int = 8000) -> None:
    """Start FastAPI service + Prometheus /metrics + /ui Trace Viewer."""
    fastapi_app = create_app()
    uvicorn.run(fastapi_app, host=host, port=port)


@app.command()
def worker() -> None:
    """Start standalone async task worker."""
    asyncio.run(run_worker_loop())


@app.command()
def smoke(
    mode: RunMode = RunMode.HARNESS,
    max_tasks: int = 2,
    use_live_llm: bool = typer.Option(
        False, "--use-live-llm/--offline", help="Use live migrated LLM API or offline stub."
    ),
) -> None:
    """Run an end-to-end smoke evaluation across built-in tasks."""

    async def _run() -> None:
        tasks = get_builtin_smoke_tasks()[:max_tasks]
        llm_override = (
            None
            if use_live_llm
            else _OfflineCanonicalLLM({t.instruct_prompt[:40]: t.canonical_solution for t in tasks})
        )
        rt = build_runtime(llm_override=llm_override)
        await rt.startup()
        try:
            assert rt.eval_runner is not None, "LLM provider not configured; check `.env.local`."
            summary = await rt.eval_runner.execute_batch(
                tasks=tasks,
                mode=mode,
                dataset_split=DatasetSplit.SMOKE,
            )
            typer.echo(
                json.dumps(
                    {
                        "run_id": summary.run.run_id,
                        "mode": summary.run.mode.value,
                        "model": summary.run.model_name,
                        "pass_rate": summary.pass_rate,
                        "total_tokens": summary.total_tokens,
                        "total_cost_usd": summary.total_cost_usd,
                        "avg_latency_ms": summary.avg_latency_ms,
                        "failure_breakdown": summary.failure_breakdown,
                        "tasks": [
                            {
                                "task_id": t.task_id,
                                "status": t.status.value,
                                "passed": t.final_passed,
                                "steps": t.current_step,
                            }
                            for t in summary.tasks
                        ],
                    },
                    indent=2,
                    ensure_ascii=False,
                )
            )
        finally:
            await rt.shutdown()

    asyncio.run(_run())


if __name__ == "__main__":
    app()
