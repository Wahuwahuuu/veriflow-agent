"""Performance benchmark suite for VeriFlow Agent.

Benchmarks:
1. `--mode sqlite-sql`: Inserts N synthetic step traces (default 50k) and compares
   full-table scan vs composite index `(run_id, error_category, created_at DESC)` P50/P99 & EXPLAIN.
2. `--mode docker-pool`: Compares Cold `docker run` vs Warm Pool `docker exec` P50/P99 latency
   (requires OrbStack / Docker running + `make sandbox-build`).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import sqlite3
import statistics
import tempfile
import time
from pathlib import Path

from veriflow.config import get_settings
from veriflow.sandbox.docker_pool import DockerSandboxPool


def percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((p / 100.0) * (len(ordered) - 1)))))
    return round(ordered[idx], 3)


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


async def bench_docker_pool(trials: int = 10) -> dict[str, object]:
    settings = get_settings()
    code = "def task_func(x):\n    return x * 2\n"
    test_code = (
        "import unittest\n"
        "class T(unittest.TestCase):\n"
        "    def test_ok(self):\n"
        "        self.assertEqual(task_func(21), 42)\n"
    )

    cold_pool = DockerSandboxPool(settings, warm_pool=False)
    warm_pool = DockerSandboxPool(settings, warm_pool=True)
    cold_ms: list[float] = []
    warm_ms: list[float] = []

    for _ in range(trials):
        res = await cold_pool.execute(code, test_code)
        assert res.passed, res.stderr
        cold_ms.append(res.duration_ms)

    await warm_pool.start()
    try:
        for _ in range(trials):
            res = await warm_pool.execute(code, test_code)
            assert res.passed, res.stderr
            warm_ms.append(res.duration_ms)
    finally:
        await warm_pool.stop()

    speedup = round(statistics.median(cold_ms) / max(0.001, statistics.median(warm_ms)), 2)
    return {
        "benchmark": "docker_cold_vs_warm_pool",
        "trials": trials,
        "cold_ms": {"p50": percentile(cold_ms, 50), "p99": percentile(cold_ms, 99)},
        "warm_ms": {"p50": percentile(warm_ms, 50), "p99": percentile(warm_ms, 99)},
        "p50_speedup_x": speedup,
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


if __name__ == "__main__":
    main()
