"""Read only the approved M4 development evidence. Never load a task from Parquet."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

from veriflow.eval.blind_verify import safe_error_type
from veriflow.eval.catalog import verified_bytes
from veriflow.rsi.gate import ANCHOR_HASH, population_hash
from veriflow.schemas import BenchmarkTask, DatasetSplit, StepPhase, StepTrace

SEED = "veriflow-m5-anchor-v1"
M4 = Path("outputs/m4/m4-evolution-v1")
REPORT_SHA = "aa28e8a726eaa9cb770fc80ed072777759fb7449096a75959e3e1831f6051b30"
DB_SHA = "3870fc551d3d7f01b5cc1096b05b2e0d34080ebcb0952f03dde8876469a8759e"
SOURCE_RUN = "m4-evolution-v1-harness"


def partition(rows: list[dict[str, Any]]) -> tuple[list[str], list[str]]:
    quota = {(True, True): 3, (False, True): 1, (True, False): 8, (False, False): 4}
    ids = [t["task_id"] for t in rows]
    if (
        len(ids) != 49
        or len(set(ids)) != 49
        or any(type(r[k]) is not bool for r in rows for k in ("passed", "last_self_test_passed"))
    ):
        raise ValueError("Incomplete development population")
    selected = set()
    for (public, passed), n in quota.items():
        group = [
            r["task_id"]
            for r in rows
            if r["passed"] is passed and r["last_self_test_passed"] is public
        ]
        selected.update(
            sorted(group, key=lambda tid: hashlib.sha256((SEED + "|" + tid).encode()).digest())[:n]
        )
    anchors = [t for t in ids if t in selected]
    if len(anchors) != 16 or population_hash(anchors) != ANCHOR_HASH:
        raise ValueError("Anchor set differs from the pre-registered sample")
    return [t for t in ids if t not in selected], anchors


def read_evolution(tasks: list[BenchmarkTask]) -> tuple[dict[str, list[StepTrace]], list[str]]:
    report = json.loads(verified_bytes(M4 / "report.json", REPORT_SHA))
    arm = report["arms"]["harness"]
    rows = arm["tasks"]
    if (
        report["config"]["split"] != "evolution"
        or arm["run_id"] != SOURCE_RUN
        or arm["status"] != "completed"
        or any(t.split != DatasetSplit.EVOLUTION for t in tasks)
        or [r["task_id"] for r in rows] != [t.task_id for t in tasks]
    ):
        raise ValueError("Unexpected M4 population")
    sources, anchors = partition(rows)
    path = M4 / "traces.db"
    verified_bytes(path, DB_SHA)
    result = {}
    with closing(
        sqlite3.connect(path.absolute().as_uri() + "?mode=ro&immutable=1", uri=True)
    ) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        run = db.execute(
            "SELECT status,dataset_split,mode FROM runs WHERE run_id=?", (SOURCE_RUN,)
        ).fetchone()
        if not run or tuple(run) != ("completed", "evolution", "harness"):
            raise ValueError("Invalid M4 run")
        for tid in sources:
            # Projection happens in SQL first. Never deserialize arbitrary blind evidence.
            traces = []
            for row in db.execute(
                """
                SELECT run_id,task_id,phase,step_idx,idempotency_key,passed,error_category,
                    CASE WHEN phase='blind_verify' THEN '' ELSE code_snapshot END code_snapshot,
                    CASE WHEN phase='blind_verify' THEN '' ELSE stderr_compact END stderr_compact,
                    CASE WHEN phase='blind_verify' THEN error_signature ELSE '' END error_signature
                  FROM step_traces WHERE run_id=? AND task_id=? ORDER BY step_idx,id""",
                (SOURCE_RUN, tid),
            ):
                data = dict(row)
                data["error_signature"] = safe_error_type(data["error_signature"])
                traces.append(StepTrace.model_validate(data))
            expected = next(r for r in rows if r["task_id"] == tid)
            if (
                sum(t.phase == StepPhase.BLIND_VERIFY for t in traces) != 1
                or traces[-1].phase != StepPhase.BLIND_VERIFY
                or traces[-1].passed != expected["passed"]
                or traces[-1].error_category.value != expected["category"]
            ):
                raise ValueError("M4 evidence mismatch")
            result[tid] = traces
    return result, anchors
