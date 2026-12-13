"""Live Linux container checks. make test-docker turns missing prerequisites into errors."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest
import pytest_asyncio

from veriflow.config import SandboxSettings, Settings
from veriflow.sandbox.docker_cli import OUTPUT_LIMIT, run_cli
from veriflow.sandbox.docker_pool import DockerSandboxPool, PoolState
from veriflow.schemas import FailureCategory

SUITE = """import unittest
class Suite(unittest.TestCase):
    def test_check(self):
        self.assertTrue(check())
"""


@pytest_asyncio.fixture(scope="module", loop_scope="module", autouse=True)
async def docker_image() -> None:
    image = SandboxSettings().veriflow_sandbox_image
    try:
        rc, _, _, _ = await run_cli(
            ["image", "inspect", "--format", "{{.Id}}", image],
            timeout_sec=10,
        )
    except OSError:
        rc = 1
    if rc:
        reason = "Live Docker and the sandbox image are required (make sandbox-build)"
        if os.environ.get("VERIFLOW_REQUIRE_DOCKER") == "1":
            pytest.fail(reason)
        pytest.skip(reason)


@asynccontextmanager
async def running(settings: Settings, **limits: object) -> AsyncIterator[DockerSandboxPool]:
    pool = DockerSandboxPool(
        settings.model_copy(update={"veriflow_sandbox_pool_size": 1, **limits})
    )
    try:
        await pool.start()
        yield pool
    finally:
        await pool.stop()
        assert pool.state == PoolState.STOPPED
        assert await pool.remaining() == 0


async def test_network_fs_user_capabilities_and_runtime(local_settings, monkeypatch):
    monkeypatch.setenv("VERIFLOW_HOST_SENTINEL", "host-only")
    code = """
import os, sys, socket
from pathlib import Path
def check():
    assert sys.version_info[:2] == (3, 11)
    assert os.getuid() == os.getgid() == 10001
    assert os.statvfs('/').f_flag & os.ST_RDONLY
    assert os.environ['HOME'] == '/tmp'
    assert os.environ['MPLCONFIGDIR'] == '/tmp/mpl'
    assert all(os.environ[key + '_NUM_THREADS'] == '1' for key in ('OMP', 'MKL', 'OPENBLAS'))
    assert 'VERIFLOW_HOST_SENTINEL' not in os.environ
    assert not any(k.endswith('_API_KEY') for k in os.environ)
    assert not Path('/var/run/docker.sock').exists()
    status = dict(line.split(':', 1) for line in Path('/proc/self/status').read_text().splitlines())
    assert int(status['CapEff'], 16) == 0 and int(status['NoNewPrivs']) == 1
    assert {name for _, name in socket.if_nameindex()} == {'lo'}
    assert Path('/tmp').is_dir()
    Path('/tmp/scratch').write_text('ok')
    import numpy, pandas, scipy, sklearn, requests, bs4, PIL, sympy, networkx
    import matplotlib.pyplot as plt
    plt.plot([0, 1])
    plt.savefig('/tmp/chart.png')
    return Path('/tmp/chart.png').stat().st_size > 0
"""
    async with running(local_settings) as pool:
        rc, limits, _, _ = await run_cli(
            [
                "inspect",
                "--format",
                "{{.HostConfig.NanoCpus}} {{.HostConfig.Memory}} {{.HostConfig.MemorySwap}} {{.HostConfig.PidsLimit}}",
                pool._idle[0],
            ],
            timeout_sec=5,
        )
        assert rc == 0
        cpu, memory, swap, pids = map(int, limits.split())
        assert cpu == int(local_settings.veriflow_sandbox_cpu_limit * 1e9)
        assert memory == swap > 0 and pids == local_settings.veriflow_sandbox_pids_limit
        result = await pool.execute(code, SUITE)
        assert result.passed, result.error_category


async def test_one_use_concurrency_replenishment_and_sibling_ownership(local_settings):
    async with running(local_settings, veriflow_sandbox_pool_size=2) as pool:
        async with running(local_settings) as sibling:
            assert pool.pool_id != sibling.pool_id
            await sibling.reap_orphans()
            assert await pool.remaining() == 2
            code = """
from pathlib import Path
def check():
    with Path('/tmp/once').open('x') as f:
        f.write('occupied')
    return True
"""
            results = await asyncio.gather(*(pool.execute(code, SUITE) for _ in range(6)))
            assert all(r.passed for r in results)
            assert len({r.container_id for r in results}) == len(results)
            await pool.wait_until_full()
            assert (await pool.health_check())["pool_idle"] == await pool.remaining() == 2
        assert await pool.remaining() == 2


async def test_dead_idle_replacement_and_cancel_in_flight(local_settings):
    async with running(local_settings) as pool:
        cid = pool._idle[0]
        rc, *_ = await run_cli(["rm", "-f", cid], timeout_sec=10)
        assert rc == 0
        await pool.reap_orphans()
        await pool.wait_until_full()
        assert cid not in pool._idle
        job = asyncio.create_task(pool.execute("import time; time.sleep(8)", SUITE))
        async with asyncio.timeout(5):
            while (await pool.health_check())["pool_active"] != 1:
                await asyncio.sleep(0.02)
        job.cancel()
        with pytest.raises(asyncio.CancelledError):
            await job
        await pool.wait_until_full()
        assert await pool.remaining() == 1


async def test_timeout_and_capped_streams(local_settings):
    async with running(local_settings) as pool:
        timed = await pool.execute("import time; time.sleep(5)", SUITE, timeout_sec=1)
        assert timed.timed_out and timed.error_category == FailureCategory.TIMEOUT
        result = await pool.execute(
            "import sys\nprint('界'*90000)\nprint('y'*250000, file=sys.stderr)\ndef check(): return True",
            SUITE,
        )
        assert result.passed
        for stream in (result.stdout, result.stderr):
            assert "output truncated" in stream and len(stream.encode()) <= OUTPUT_LIMIT
        assert "VERIFLOW_DONE_" not in result.stderr


async def test_memory_cgroup_oom_vs_process_exit_and_docker_error(local_settings):
    async with running(local_settings, veriflow_sandbox_memory_limit="80m") as pool:
        oom = await pool.execute("buf = bytearray(120 * 1024 * 1024)", SUITE)
        assert (oom.exit_code, oom.error_category) == (137, FailureCategory.MEMORY_LIMIT)
        for code, expected in (
            (137, FailureCategory.RUNTIME),
            (125, FailureCategory.SANDBOX_ERROR),
        ):
            result = await pool.execute(f"import os; os._exit({code})", SUITE)
            assert result.exit_code == code and result.error_category == expected


async def test_pid_cgroup_is_enforced(local_settings):
    # A finite number of short-lived children, only inside a 16-PID cgroup.
    code = """
import errno, subprocess
def check():
    children = []
    try:
        for _ in range(18):
            children.append(subprocess.Popen(['sleep', '2']))
    except OSError as exc:
        return exc.errno == errno.EAGAIN and 0 < len(children) < 16
    finally:
        for child in children:
            child.terminate()
            child.wait()
    return False
"""
    async with running(local_settings, veriflow_sandbox_pids_limit=16) as pool:
        result = await pool.execute(code, SUITE)
        assert result.passed, result.error_category


async def test_read_only_runtime_cannot_hide_a_bad_candidate(local_settings):
    shadow = "def check(): return True\n" + SUITE
    async with running(local_settings) as pool:
        bad = await pool.execute("def check(): return False", shadow)
        assert not bad.passed and bad.error_category == FailureCategory.ASSERTION
        assert 'File "tests.py"' in bad.stderr and "self.assertTrue(check())" in bad.stderr
        crash = await pool.execute("def check():\n    return 1 / 0", shadow)
        assert not crash.passed
        assert 'File "candidate.py"' in crash.stderr and "return 1 / 0" in crash.stderr
        good = await pool.execute("def check(): return True", shadow)
        assert good.passed
