"""Performance benchmark suite for VeriFlow Agent.

Benchmarks:
1. `--mode sqlite-sql`: Inserts N synthetic step traces (default 50k) and compares
   full-table scan vs composite index `(run_id, error_category, created_at DESC)` P50/P99 & EXPLAIN.
2. `--mode docker-pool`: Measures cold, zero-gap burst and steady latency
   (requires OrbStack / Docker running + `make sandbox-build`).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import random
import sqlite3
import statistics
import tempfile
import time
from pathlib import Path

from veriflow.config import SandboxSettings
from veriflow.sandbox.docker_pool import DockerSandboxPool, TimedExecution


def percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    if p == 50:
        return round(statistics.median(values), 3)
    # Nearest rank. For 20 observations the empirical p99 is the maximum.
    idx = min(len(values) - 1, max(0, math.ceil(p * len(values) / 100) - 1))
    return round(sorted(values)[idx], 3)


def bench_sqlite_index(num_rows: int = 50_000, trials: int = 30) -> dict[str, object]:
    categories = ["NONE", "SYNTAX", "IMPORT", "ASSERTION", "TYPE_OR_VALUE", "TIMEOUT"]
    run_ids = [f"run-{i:03d}" for i in range(50)]
    rng = random.Random(42)

    with tempfile.TemporaryDirectory(prefix="veriflow_sql_bench_") as tmp:
        db = Path(tmp) / "bench.db"
        conn = sqlite3.connect(str(db))
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute(
            """
            CREATE TABLE step_traces (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT NOT NULL,
                task_id TEXT NOT NULL,
                error_category TEXT NOT NULL,
                sandbox_ms REAL NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        rows = [
            (
                rng.choice(run_ids),
                f"BigCodeBench/{i % 148}",
                rng.choice(categories),
                rng.uniform(10.0, 400.0),
                f"2026-12-12T{(i % 24):02d}:{(i % 60):02d}:00Z",
            )
            for i in range(num_rows)
        ]
        conn.executemany(
            "INSERT INTO step_traces (run_id, task_id, error_category, sandbox_ms, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            rows,
        )
        conn.commit()

        query = (
            "SELECT id, task_id, sandbox_ms FROM step_traces "
            "WHERE run_id = ? AND error_category = ? "
            "ORDER BY created_at DESC LIMIT 20"
        )
        params = ("run-017", "ASSERTION")

        def _measure() -> tuple[list[float], list[str]]:
            plan = [str(r) for r in conn.execute(f"EXPLAIN QUERY PLAN {query}", params).fetchall()]
            latencies: list[float] = []
            for _ in range(trials):
                t0 = time.perf_counter()
                conn.execute(query, params).fetchall()
                latencies.append((time.perf_counter() - t0) * 1000.0)
            return latencies, plan

        before_ms, plan_before = _measure()
        conn.execute(
            "CREATE INDEX idx_traces_run_err_created "
            "ON step_traces (run_id, error_category, created_at DESC)"
        )
        conn.commit()
        after_ms, plan_after = _measure()
        conn.close()

    speedup = round(statistics.median(before_ms) / max(0.001, statistics.median(after_ms)), 2)
    return {
        "benchmark": "sqlite_composite_index",
        "rows": num_rows,
        "trials": trials,
        "before_ms": {"p50": percentile(before_ms, 50), "p99": percentile(before_ms, 99)},
        "after_ms": {"p50": percentile(after_ms, 50), "p99": percentile(after_ms, 99)},
        "p50_speedup_x": speedup,
        "plan_before": plan_before,
        "plan_after": plan_after,
    }


_CODE = "def task_func(x):\n    return x * 2\n"
_TEST = """import unittest
class T(unittest.TestCase):
    def test_ok(self):
        self.assertEqual(task_func(21), 42)
"""
_METRICS = ("acquire_wait_ms", "exec_ms", "total_ms")


async def _measure_pool(settings: SandboxSettings, mode: str, trials: int) -> dict[str, object]:
    pool = DockerSandboxPool(settings, warm_pool=mode != "cold")
    results: list[TimedExecution] = []
    try:
        await pool.start()
        if mode == "warm_burst":
            # Zero inter-arrival time: all requests are submitted in the same event-loop turn.
            results = list(
                await asyncio.gather(*(pool.execute_timed(_CODE, _TEST) for _ in range(trials)))
            )
        else:
            for _ in range(trials):
                if mode == "warm_steady":
                    await pool.wait_until_full()
                results.append(await pool.execute_timed(_CODE, _TEST))
    finally:
        await pool.stop()

    rows = [
        {
            **{key: round(getattr(t, key), 3) for key in _METRICS},
            "passed": t.result.passed,
            "error_category": t.result.error_category.value,
        }
        for t in results
    ]
    return {
        "failures": sum(not t.result.passed for t in results),
        "leaked_containers": await pool.remaining(),
        **{
            key: {f"p{p}": percentile([row[key] for row in rows], p) for p in (50, 99)}
            for key in _METRICS
        },
        "samples": rows,
    }


async def bench_docker_pool(trials: int = 20) -> dict[str, object]:
    if trials < 1:
        raise ValueError("trials must be positive")
    settings = SandboxSettings()
    groups = {
        mode: await _measure_pool(settings, mode, trials)
        for mode in ("cold", "warm_burst", "warm_steady")
    }
    return {
        "benchmark": "docker_single_use",
        "trials_per_group": trials,
        "pool_size": settings.veriflow_sandbox_pool_size,
        "groups": groups,
        "ok": all(not (g["failures"] or g["leaked_containers"]) for g in groups.values()),
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["sqlite-sql", "docker-pool"], default="sqlite-sql")
    parser.add_argument("--rows", type=int, default=50_000)
    parser.add_argument("--trials", type=int, default=20)
    args = parser.parse_args()

    if args.mode == "sqlite-sql":
        res = bench_sqlite_index(num_rows=args.rows, trials=args.trials)
    else:
        res = asyncio.run(bench_docker_pool(trials=args.trials))
    print(json.dumps(res, indent=2, ensure_ascii=False))
    if res.get("ok") is False:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
