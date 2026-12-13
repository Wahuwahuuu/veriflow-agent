"""FastAPI async service exposing Run/Trace APIs, Prometheus /metrics, and /ui Trace Viewer."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse

from veriflow.api.templates import render_run_detail_html, render_runs_index_html
from veriflow.config import Settings
from veriflow.eval.blind_verify import public_reason, public_run, public_trace
from veriflow.eval.catalog import check_mode
from veriflow.observability.logging import trace_id_var
from veriflow.observability.metrics import render_prometheus_metrics
from veriflow.runtime import RuntimeContainer, build_runtime
from veriflow.schemas import (
    CreateRunRequest,
    RunRecord,
    StepTrace,
    TaskRecord,
    TaskStatus,
)


async def _dispatch_missing(container: RuntimeContainer, run: RunRecord) -> None:
    """Replay missing submissions on API startup after a partial Redis publish."""
    # Redis deduplicates by dispatch_key even if a pending message is redelivered.
    existing = {
        t.task_id
        for t in await container.store.list_tasks(run.run_id)
        if t.status in (TaskStatus.SUCCEEDED, TaskStatus.FAILED)
    }
    for task_id in run.config_json["task_ids"]:
        if task_id not in existing:
            await container.queue.enqueue(
                {
                    "run_id": run.run_id,
                    "task_id": task_id,
                    "dispatch_key": f"{run.run_id}:{task_id}",
                    "mode": run.mode.value,
                    "max_steps": run.config_json["max_steps"],
                    "rsi_version": run.rsi_version,
                }
            )


def create_app(
    *,
    runtime: RuntimeContainer | None = None,
    settings: Settings | None = None,
) -> FastAPI:
    container = runtime or build_runtime(settings=settings)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        await container.startup()
        try:
            # Prefer filtering in SQL so old interrupted publishes survive long run histories.
            unfinished = getattr(container.store, "list_unfinished_runs", None)
            runs = await unfinished() if unfinished else await container.store.list_runs()
            for run in runs:
                if (
                    run.status in ("running", "queued")
                    and run.config_json.get("dispatch") == "queue"
                ):
                    await _dispatch_missing(container, run)
            yield
        finally:
            await container.shutdown()

    app = FastAPI(
        title="VeriFlow Agent Platform",
        version="0.1.0",
        description="Production-grade sandboxed coding agent harness & RSI evaluation service.",
        lifespan=lifespan,
    )
    app.state.runtime = container

    @app.middleware("http")
    async def attach_trace_id(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        tid = request.headers.get("X-Trace-Id") or uuid.uuid4().hex[:12]
        token = trace_id_var.set(tid)
        try:
            resp = await call_next(request)
            resp.headers["X-Trace-Id"] = tid
            return resp
        finally:
            trace_id_var.reset(token)

    @app.get("/health")
    async def health() -> dict[str, object]:
        sb_health = await container.sandbox.health_check()
        return {
            "status": "ok",
            "config": container.settings.safe_public_summary(),
            "sandbox": sb_health,
        }

    @app.get("/ready")
    async def ready() -> dict[str, object]:
        sb = await container.sandbox.health_check()
        return {
            "ready": bool(sb.get("ready", False)),
            "store": container.store.backend_name,
            "queue": container.queue.backend_name,
            "sandbox": sb,
        }

    @app.get("/metrics")
    async def metrics() -> Response:
        payload, content_type = render_prometheus_metrics()
        return Response(content=payload, media_type=content_type)

    @app.get("/api/v1/runs", response_model=list[RunRecord])
    async def list_runs(limit: int = 20) -> list[RunRecord]:
        return [
            public_run(r) for r in await container.store.list_runs(limit=min(max(1, limit), 100))
        ]

    @app.post("/api/v1/runs", response_model=RunRecord, status_code=202)
    async def create_run(
        req: CreateRunRequest,
        background_tasks: BackgroundTasks,
    ) -> RunRecord:
        allowed = await container.queue.allow_request("api:create_run", limit=30, window_sec=60)
        if not allowed:
            raise HTTPException(status_code=429, detail="Rate limit exceeded for /api/v1/runs")

        try:
            check_mode(req.dataset_split, req.mode)
            selected = container.catalog.select(
                req.dataset_split, req.task_ids, limit=req.max_tasks
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=400, detail="Invalid selection or unavailable dataset"
            ) from exc

        run_id = f"run-{uuid.uuid4().hex[:10]}"
        run = RunRecord(
            run_id=run_id,
            mode=req.mode,
            dataset_split=req.dataset_split,
            model_name=container.settings.openai_model,
            rsi_version=req.rsi_version,
            status="queued",
            config_json={
                "max_steps": req.max_steps,
                "task_ids": [t.task_id for t in selected],
                "dispatch": "inline" if req.execute_inline else "queue",
            },
        )
        runner = container.eval_runner
        if req.execute_inline and runner is None:
            raise HTTPException(status_code=503, detail="LLM provider not configured")
        await container.store.create_run(run)

        if req.execute_inline and runner is not None:
            background_tasks.add_task(
                runner.execute_batch,
                tasks=selected,
                mode=req.mode,
                dataset_split=req.dataset_split,
                max_steps=req.max_steps,
                rsi_version=req.rsi_version,
                run_id=run_id,
            )
        else:
            await _dispatch_missing(container, run)
        return run

    @app.get("/api/v1/runs/{run_id}")
    async def get_run_detail(run_id: str) -> dict[str, object]:
        run = await container.store.get_run(run_id)
        if run is None:
            raise HTTPException(status_code=404, detail=f"Run {run_id} not found")
        tasks: list[TaskRecord] = await container.store.list_tasks(run_id)
        # Candidate snapshots are available on the public online trace endpoint.
        return {
            "run": public_run(run),
            "tasks": [
                t.model_copy(update={"final_code": "", "circuit_reason": public_reason(t)})
                for t in tasks
            ],
        }

    @app.get("/api/v1/runs/{run_id}/traces", response_model=list[StepTrace])
    async def get_run_traces(run_id: str, task_id: str | None = None) -> list[StepTrace]:
        run = await container.store.get_run(run_id)
        if run is None:
            raise HTTPException(status_code=404, detail=f"Run {run_id} not found")
        traces = await container.store.list_steps(run_id, task_id=task_id)
        return [public_trace(t) for t in traces]

    @app.get("/ui", response_class=HTMLResponse)
    async def ui_index() -> HTMLResponse:
        runs = await container.store.list_runs(limit=30)
        html_body = render_runs_index_html(
            [public_run(r) for r in runs], container.settings.safe_public_summary()
        )
        return HTMLResponse(content=html_body)

    @app.get("/ui/runs/{run_id}", response_class=HTMLResponse)
    async def ui_run_detail(run_id: str) -> HTMLResponse:
        run = await container.store.get_run(run_id)
        if run is None:
            raise HTTPException(status_code=404, detail=f"Run {run_id} not found")
        tasks = await container.store.list_tasks(run_id)
        traces = await container.store.list_steps(run_id)
        return HTMLResponse(
            content=render_run_detail_html(run, tasks, [public_trace(t) for t in traces])
        )

    return app
