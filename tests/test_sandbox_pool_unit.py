"""Deterministic lifecycle, transport, ownership and discovery tests without Docker."""

from __future__ import annotations

import asyncio
import re
from unittest.mock import AsyncMock

import pytest

from veriflow.sandbox import docker_pool
from veriflow.sandbox.docker_cli import OUTPUT_LIMIT, _drain
from veriflow.sandbox.docker_pool import DockerSandboxPool, PoolState
from veriflow.sandbox.local import LocalSubprocessSandbox
from veriflow.schemas import FailureCategory


class FakePool(DockerSandboxPool):
    """Emulate the daemon independently of pool bookkeeping, with controllable races."""

    def __init__(self, settings, *, size=1, warm=True):
        super().__init__(
            settings.model_copy(update={"veriflow_sandbox_pool_size": size}), warm_pool=warm
        )
        self.containers = {}
        self.commands = []
        self.launches = self.fail_at = self.failed_removals = 0
        self.launch, self.execute_ready, self.remove = (asyncio.Event() for _ in range(3))
        self.launch.set()
        self.execute_ready.set()
        self.remove.set()
        self.entered = {cmd: asyncio.Event() for cmd in ("run", "exec", "rm")}

    async def _run_cli(self, args, *, timeout_sec, data=b"", **kwargs):
        cmd = args[0]
        self.commands.append((args, data))
        if cmd in self.entered:
            self.entered[cmd].set()
        rc, out, err = 0, "", ""
        if cmd == "ps":
            out = "\n".join(self.containers.values())
        elif cmd == "run":
            self.launches += 1
            cid = f"{self.launches:064x}"
            name = args[args.index("--name") + 1]
            self.containers[cid] = f"{cid}|{name}|{self.pool_id}|{self.owner}|running"
            await self.launch.wait()
            if self.launches == self.fail_at:
                rc = 125
            else:
                out = cid
        elif cmd == "rm":
            await self.remove.wait()
            if self.failed_removals:
                self.failed_removals -= 1
                rc = 1
            else:
                self.containers.pop(args[-1], None)
        elif cmd == "exec":
            await self.execute_ready.wait()
            err = "\n" + re.search(r"VERIFLOW_DONE_[0-9a-f]{32}", data.decode()).group() + "\n"
        elif cmd == "info":
            out = "mock"
        else:
            raise AssertionError(cmd)
        return rc, out, err, False


@pytest.mark.parametrize(
    ("rc", "state", "category"),
    [
        (137, "true true", FailureCategory.MEMORY_LIMIT),
        (137, "false true", FailureCategory.RUNTIME),
        (137, "false false", FailureCategory.SANDBOX_ERROR),
        (125, "false true", FailureCategory.SANDBOX_ERROR),
        (125, "true false", FailureCategory.SANDBOX_ERROR),
        (1, "", FailureCategory.SANDBOX_ERROR),
    ],
)
async def test_inspect_oom_not_exit_number(local_settings, rc, state, category):
    pool = FakePool(local_settings)
    pool._run_cli = AsyncMock(
        side_effect=[(rc, "", "", False), (0 if state else 1, state, "", False)]
    )
    result = await pool._evaluate("cid", b"input", "marker", 10)
    assert result.error_category == category
    assert pool._run_cli.await_args.args[0][0] == "inspect"


async def test_idempotence_stdin_scope_and_one_use(local_settings):
    pool = FakePool(local_settings, size=2)
    await asyncio.gather(pool.start(), pool.start())
    assert pool.state == PoolState.RUNNING and pool.launches == 2
    results = await asyncio.gather(
        *(pool.execute("candidate_sentinel", "suite_sentinel") for _ in range(5))
    )
    assert len({r.container_id for r in results if r.passed}) == 5
    await pool.wait_until_full(2)
    assert pool.launches == 7 and len(pool.containers) == 2
    for args, stdin in pool.commands:
        assert "sentinel" not in " ".join(args)
        if args[0] == "exec":
            assert args[1] == "-i" and args[-1] == "-"
            assert b"candidate_sentinel" in stdin and b"suite_sentinel" in stdin
        if args[0] == "run":
            assert f"veriflow.pool_id={pool.pool_id}" in args
            assert f"veriflow.owner={pool.owner}" in args
    await asyncio.gather(pool.stop(), pool.stop())
    assert pool.state == PoolState.STOPPED and not pool.containers
    await pool.start()
    await pool.stop()
    assert not pool.containers


async def test_parallel_start_and_interrupted_refill_are_bounded(local_settings):
    pool = FakePool(local_settings, size=4)
    pool.launch.clear()
    startup = asyncio.create_task(pool.start())
    async with asyncio.timeout(2):
        while pool.launches < 4:
            await asyncio.sleep(0)
    assert len(pool.containers) == len(pool._launching) == 4
    pool.launch.set()
    await startup
    pool.launch.clear()
    pool.entered["run"].clear()
    await asyncio.gather(*(pool.execute("x", "y") for _ in range(4)))
    await asyncio.wait_for(pool.entered["run"].wait(), 2)
    assert 1 <= len(pool.containers) <= 4
    stop = asyncio.create_task(pool.stop())
    async with asyncio.timeout(2):
        while pool.state != PoolState.STOPPING:
            await asyncio.sleep(0)
    pool.launch.set()
    await stop
    assert not pool.containers and not pool._launching


async def test_partial_start_rollback_and_refill_retry(local_settings):
    pool = FakePool(local_settings, size=2)
    pool.fail_at = 2
    with pytest.raises(RuntimeError, match="125"):
        await pool.start()
    assert pool.state == PoolState.STOPPED and not pool.containers
    await pool.start()
    pool.fail_at = pool.launches + 1
    assert (await pool.execute("x", "y")).passed
    await pool.wait_until_full(3)
    assert len(pool.containers) == 2
    await pool.stop()


@pytest.mark.parametrize("warm", [True, False])
async def test_cancel_during_container_creation(local_settings, warm):
    pool = FakePool(local_settings, warm=warm)
    pool.launch.clear()
    job = asyncio.create_task(pool.start() if warm else pool.execute("x", "y"))
    await asyncio.wait_for(pool.entered["run"].wait(), 2)
    assert pool.state == (PoolState.STARTING if warm else PoolState.RUNNING)
    job.cancel()
    await asyncio.sleep(0)
    pool.launch.set()
    with pytest.raises(asyncio.CancelledError):
        await job
    assert not pool.containers
    if warm:
        assert pool.state == PoolState.STOPPED
    await pool.stop()


async def test_cancel_stop_while_busy_and_with_waiters(local_settings):
    pool = FakePool(local_settings)
    pool.execute_ready.clear()
    pool.remove.clear()
    await pool.start()
    calls = [asyncio.create_task(pool.execute("x", "y")) for _ in range(3)]
    await asyncio.wait_for(pool.entered["exec"].wait(), 2)
    stop = asyncio.create_task(pool.stop())
    await asyncio.wait_for(pool.entered["rm"].wait(), 2)
    assert pool.state == PoolState.STOPPING
    with pytest.raises(RuntimeError, match="stopping"):
        await pool.execute("x", "y")
    stop.cancel()
    await asyncio.sleep(0)
    stop.cancel()
    pool.remove.set()
    with pytest.raises(asyncio.CancelledError):
        await stop
    assert all(
        isinstance(t, asyncio.CancelledError)
        for t in await asyncio.gather(*calls, return_exceptions=True)
    )
    assert pool.state == PoolState.STOPPED and not pool.containers and not pool._jobs
    assert pool._maintainer is None


async def test_wait_timeout_and_retirement_retry_do_not_overfill(local_settings):
    pool = FakePool(local_settings)
    pool.execute_ready.clear()
    await pool.start()
    busy = asyncio.create_task(pool.execute("x", "y"))
    await asyncio.wait_for(pool.entered["exec"].wait(), 2)
    failed = await pool.execute("x", "y", timeout_sec=1)
    assert failed.timed_out and failed.error_category == FailureCategory.SANDBOX_ERROR
    assert pool.launches == 1
    pool.failed_removals = 1
    pool.execute_ready.set()
    assert (await busy).error_category == FailureCategory.SANDBOX_ERROR
    await pool.wait_until_full(2)
    assert len(pool.containers) == 1 and pool.launches == 2
    pool.failed_removals = 3
    with pytest.raises(RuntimeError, match="remain"):
        await pool.stop()
    assert pool.state == PoolState.STOPPING
    with pytest.raises(RuntimeError, match="incomplete"):
        await pool.start()
    await pool.stop()
    assert pool.state == PoolState.STOPPED and not pool.containers


async def test_reap_provably_dead_local_owner_only(local_settings, monkeypatch):
    pool = FakePool(local_settings)
    host, _ = pool.owner.split(":")

    def probe(pid, signal):
        assert signal == 0
        if pid == 77:
            raise ProcessLookupError
        if pid == 78:
            raise PermissionError

    monkeypatch.setattr(docker_pool.os, "kill", probe)
    owners = [pool.owner, f"{host}:77", f"{host}:78", "remote:77", "unknown", ""]
    for i, owner in enumerate(owners, 10):
        cid = f"{i:064x}"
        pool.containers[cid] = f"{cid}|other|{'a' * 32}|{owner}|running"
    await pool.start()
    assert f"{11:064x}" not in pool.containers
    assert len(pool.containers) == len(owners)
    await pool.stop()
    assert len(pool.containers) == len(owners) - 1


@pytest.mark.parametrize("size", [0, 41, OUTPUT_LIMIT, OUTPUT_LIMIT + 1, 3 * OUTPUT_LIMIT])
async def test_drains_to_eof_with_bounded_head_and_tail(size):
    raw = bytes(i % 128 for i in range(size))
    reader = asyncio.StreamReader()
    reader.feed_data(raw)
    reader.feed_eof()
    text = await _drain(reader, OUTPUT_LIMIT)
    assert reader.at_eof() and len(text.encode()) <= OUTPUT_LIMIT
    if size <= OUTPUT_LIMIT:
        assert text.encode() == raw
    else:
        assert text.startswith(raw[:41].decode()) and text.endswith(raw[-41:].decode())
        assert "output truncated" in text


@pytest.mark.parametrize(
    "candidate,suite",
    [
        ("pass", "pass"),
        ("import os; os._exit(0)", "pass"),
        ("pass", "raise SystemExit(0)"),
        (
            "pass",
            "import unittest\nclass S(unittest.TestCase):\n def test_a(self): pass\n def test_b(self): self.skipTest('skip')",
        ),
        (
            "import unittest\nclass Fake(unittest.TestCase):\n def test_fake(self): pass",
            "# unittest.main()",
        ),
        (
            "pass",
            "import unittest\n@unittest.skip('skip')\nclass T(unittest.TestCase):\n def test_one(self): pass",
        ),
    ],
)
async def test_invalid_or_skipped_suite_never_passes(candidate, suite):
    result = await LocalSubprocessSandbox().execute(candidate, suite)
    assert not result.passed and result.error_category == FailureCategory.ASSERTION
