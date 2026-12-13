"""Lock the request timing protocol and failure accounting without a daemon."""

from __future__ import annotations

import asyncio

import pytest
from scripts import bench_perf

from veriflow.sandbox.docker_pool import TimedExecution
from veriflow.schemas import FailureCategory, SandboxResult


def test_median_and_nearest_rank_p99():
    values = list(range(1, 21))
    assert bench_perf.percentile(values, 50) == 10.5
    assert bench_perf.percentile(values, 99) == 20
    assert bench_perf.percentile(list(range(1, 101)), 99) == 99


class StubPool:
    def __init__(self, settings, *, warm_pool):
        self.warm = warm_pool
        self.calls = self.ready = self.active = self.peak = 0
        self.started = False

    async def start(self):
        self.started = True

    async def wait_until_full(self):
        assert self.warm and self.started and not self.active
        self.ready += 1

    async def execute_timed(self, code, test):
        assert self.started
        self.active += 1
        self.calls += 1
        i = self.calls
        self.peak = max(self.peak, self.active)
        await asyncio.sleep(0)
        self.active -= 1
        failed = i == 4
        return TimedExecution(
            SandboxResult(
                passed=not failed,
                exit_code=int(failed),
                error_category=FailureCategory.TIMEOUT if failed else FailureCategory.NONE,
                stderr="diagnostic_canary",
            ),
            acquire_wait_ms=i,
            exec_ms=10,
            total_ms=i + 12,
        )

    async def stop(self):
        self.started = False

    async def remaining(self):
        assert not self.started
        return int(not self.warm)


async def test_cold_burst_and_steady_are_separate_and_fail_closed(monkeypatch):
    pools = []

    def create(settings, *, warm_pool):
        pools.append(StubPool(settings, warm_pool=warm_pool))
        return pools[-1]

    monkeypatch.setattr(bench_perf, "DockerSandboxPool", create)
    monkeypatch.setenv("VERIFLOW_SANDBOX_POOL_SIZE", "2")
    report = await bench_perf.bench_docker_pool()
    assert report["pool_size"] == 2 and not report["ok"]
    assert "diagnostic_canary" not in str(report)
    assert [(p.warm, p.calls, p.peak, p.ready) for p in pools] == [
        (False, 20, 1, 0),
        (True, 20, 20, 0),
        (True, 20, 1, 20),
    ]
    for mode, group in report["groups"].items():
        assert group["failures"] == 1 and group["leaked_containers"] == int(mode == "cold")
        assert len(group["samples"]) == 20
        assert group["acquire_wait_ms"] == {"p50": 10.5, "p99": 20}
        assert group["exec_ms"] == {"p50": 10, "p99": 10}
        assert group["total_ms"] == {"p50": 22.5, "p99": 32}
    with pytest.raises(ValueError):
        await bench_perf.bench_docker_pool(0)


async def test_failed_benchmark_always_stops(monkeypatch):
    pool = StubPool(None, warm_pool=True)

    async def fail():
        raise TimeoutError

    pool.wait_until_full = fail
    monkeypatch.setattr(bench_perf, "DockerSandboxPool", lambda *a, **kw: pool)
    with pytest.raises(TimeoutError):
        await bench_perf._measure_pool(None, "warm_steady", 1)
    assert not pool.started
