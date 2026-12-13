"""FastAPI integration tests: /health, /metrics, /api/v1/runs, and /ui Trace Viewer."""

from __future__ import annotations

from fastapi.testclient import TestClient

from tests.conftest import ScriptedLLMProvider
from veriflow.api.app import create_app
from veriflow.config import Settings
from veriflow.eval.dataset import get_builtin_smoke_tasks
from veriflow.runtime import build_runtime


def test_api_end_to_end_run_metrics_and_ui(local_settings: Settings) -> None:
    task = get_builtin_smoke_tasks()[0]
    llm = ScriptedLLMProvider([f"```python\n{task.canonical_solution}\n```"])
    rt = build_runtime(settings=local_settings, llm_override=llm)
    app = create_app(runtime=rt)

    with TestClient(app) as client:
        r_health = client.get("/health")
        assert r_health.status_code == 200
        assert r_health.json()["status"] == "ok"
        assert "X-Trace-Id" in r_health.headers

        r_create = client.post(
            "/api/v1/runs",
            json={
                "mode": "zero_shot",
                "dataset_split": "smoke",
                "task_ids": [task.task_id],
                "execute_inline": True,
            },
        )
        assert r_create.status_code == 202
        run_id = r_create.json()["run_id"]

        r_detail = client.get(f"/api/v1/runs/{run_id}")
        assert r_detail.status_code == 200
        body = r_detail.json()
        assert body["run"]["status"] == "completed"
        assert body["tasks"][0]["final_passed"] is True

        r_traces = client.get(f"/api/v1/runs/{run_id}/traces")
        assert r_traces.status_code == 200
        assert len(r_traces.json()) == 2  # generate + blind_verify

        r_metrics = client.get("/metrics")
        assert r_metrics.status_code == 200
        assert "veriflow_task_outcomes_total" in r_metrics.text

        r_ui = client.get(f"/ui/runs/{run_id}")
        assert r_ui.status_code == 200
        assert task.task_id in r_ui.text
