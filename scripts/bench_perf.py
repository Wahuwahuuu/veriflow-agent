"""Performance benchmark suite for VeriFlow Agent.

Benchmarks:
1. `--mode sqlite-sql`: Inserts N synthetic step traces (default 50k) and compares
   full-table scan vs composite index `(run_id, error_category, created_at DESC)` P50/P99 & EXPLAIN.
2. `--mode docker-pool`: Measures cold, zero-gap burst and steady latency
   (requires OrbStack / Docker running + `make sandbox-build`).
3. `--mode pg-sql`: Compare an isolated ordinary PostgreSQL table before and after indexing.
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
import uuid
from pathlib import Path
from typing import Any

import psycopg
from psycopg import sql

from veriflow.config import SandboxSettings
from veriflow.sandbox.docker_pool import DockerSandboxPool, TimedExecution
from veriflow.store.compose import verify_compose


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


_PG_QUERY = """SELECT id, task_id, sandbox_ms FROM step_traces
WHERE run_id = %s AND error_category = %s ORDER BY created_at DESC LIMIT 20"""
_PG_PARAMS = ("run-017", "ASSERTION")


def summarize_plan(plan: dict[str, Any]) -> dict[str, object]:
    """Upper nodes already include their descendants' buffers."""
    root = plan["Plan"]
    nodes = [root]
    for node in nodes:
        nodes.extend(node.get("Plans", []))
    return {
        "nodes": [n["Node Type"] for n in nodes],
        "indexes": [n["Index Name"] for n in nodes if "Index Name" in n],
        "execution_ms": plan["Execution Time"],
        "shared_hit": root.get("Shared Hit Blocks", 0),
        "shared_read": root.get("Shared Read Blocks", 0),
        "local_hit": root.get("Local Hit Blocks", 0),
        "local_read": root.get("Local Read Blocks", 0),
        "rows_removed_by_filter": sum(
            n.get("Rows Removed by Filter", 0) * n["Actual Loops"] for n in nodes
        ),
        "returned": root["Actual Rows"],
    }


def _measure_pg(conn: psycopg.Connection[Any], trials: int) -> tuple[dict[str, Any], list[Any]]:
    conn.execute("ANALYZE step_traces")
    samples = []
    results = None
    for i in range(10 + trials):
        start = time.perf_counter_ns()
        rows = conn.execute(_PG_QUERY, _PG_PARAMS, prepare=False).fetchall()
        elapsed = (time.perf_counter_ns() - start) / 1_000_000
        if results is not None and results != rows:
            raise RuntimeError("Unstable query result")
        results = rows
        if i >= 10:
            samples.append(elapsed)
    # Keep instrumentation overhead out of all client-side timing samples.
    explained = conn.execute(
        "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + _PG_QUERY, _PG_PARAMS, prepare=False
    ).fetchone()
    if not explained or not explained[0]:
        raise RuntimeError("EXPLAIN produced no plan")
    plan = explained[0][0]
    return {
        "p50_ms": percentile(samples, 50),
        "p99_ms": percentile(samples, 99),
        **summarize_plan(plan),
        "samples_ms": samples,
        "explain": plan,
    }, results or []


def bench_postgres_index(num_rows: int = 100_000, trials: int = 100) -> dict[str, object]:
    """One transaction, one new ordinary table. Roll back even a successful run."""
    if trials < 1 or num_rows < 6000:
        raise ValueError("Need positive trials and at least 6000 rows for this top-20 query")
    cfg = verify_compose(check_redis=False)
    schema = "vf_bench_" + uuid.uuid4().hex
    name = sql.Identifier(schema)
    with psycopg.connect(cfg.veriflow_database_url, autocommit=True) as conn:
        with conn.transaction(force_rollback=True):
            conn.execute(sql.SQL("CREATE SCHEMA {}").format(name))
            conn.execute(sql.SQL("SET LOCAL search_path TO {}").format(name))
            conn.execute("""CREATE TABLE step_traces (
                id integer, run_id text, task_id text, error_category text,
                sandbox_ms double precision, created_at timestamptz
            )""")
            conn.execute(
                """
                INSERT INTO step_traces
                SELECT n,'run-'||lpad(((n-1) %% 50)::text,3,'0'),
                    'task/'||(n %% 148)::text,
                    (ARRAY['NONE','SYNTAX','IMPORT','ASSERTION','TYPE_OR_VALUE','TIMEOUT'])[
                        ((n-1)/50) %% 6 + 1],
                    ((n*37) %% 10000)/10.0,
                    TIMESTAMPTZ '2026-01-01 00:00:00+00' + n * INTERVAL '1 second'
                FROM generate_series(1,%s) n
            """,
                (num_rows,),
            )
            count = conn.execute("SELECT count(*) FROM step_traces").fetchone()
            flags = conn.execute(
                "SELECT relpersistence,relhasindex FROM pg_class WHERE oid='step_traces'::regclass"
            ).fetchone()
            if count != (num_rows,) or flags != ("p", False):
                raise RuntimeError("Benchmark requires an isolated ordinary unindexed table")
            before, original = _measure_pg(conn, trials)
            conn.execute("""CREATE INDEX idx_bench_run_error_created
                            ON step_traces (run_id,error_category,created_at DESC)""")
            after, indexed = _measure_pg(conn, trials)
            same = len(original) == 20 and original == indexed
            version = conn.info.server_version
        cleaned = conn.execute("SELECT to_regnamespace(%s) IS NULL", (schema,)).fetchone() == (
            True,
        )
    return {
        "benchmark": "pg_composite_index",
        "postgres_version": version,
        "rows": num_rows,
        "trials": trials,
        "warmups": 10,
        "query": _PG_QUERY,
        "params": _PG_PARAMS,
        "before": before,
        "after": after,
        "equal_top20": same,
        "schema_removed": cleaned,
        "p50_speedup_x": round(before["p50_ms"] / max(0.001, after["p50_ms"]), 2),
        "ok": same and cleaned,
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
    parser.add_argument(
        "--mode", choices=["sqlite-sql", "docker-pool", "pg-sql"], default="sqlite-sql"
    )
    parser.add_argument("--rows", type=int)
    parser.add_argument("--trials", type=int)
    args = parser.parse_args()

    pg = args.mode == "pg-sql"
    rows = args.rows if args.rows is not None else (100_000 if pg else 50_000)
    trials = args.trials if args.trials is not None else (100 if pg else 20)
    if pg:
        res = bench_postgres_index(rows, trials)
    elif args.mode == "sqlite-sql":
        res = bench_sqlite_index(num_rows=rows, trials=trials)
    else:
        res = asyncio.run(bench_docker_pool(trials=trials))
    print(json.dumps(res, indent=2, ensure_ascii=False))
    if res.get("ok") is False:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
