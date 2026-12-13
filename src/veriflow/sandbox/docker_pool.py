"""Single-use warm slots. An idle container can be leased exactly once."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import time
import uuid
from collections import deque
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from veriflow.config import SandboxSettings
from veriflow.context.compressor import classify_failure
from veriflow.observability.metrics import SANDBOX_EXEC_SECONDS, SANDBOX_POOL_IDLE
from veriflow.sandbox.base import check_completion, prepare_program
from veriflow.sandbox.docker_cli import finish, run_cli
from veriflow.schemas import FailureCategory, SandboxResult

logger = logging.getLogger("veriflow.sandbox.docker")
MANAGED_LABEL = "veriflow.managed=true"
_FORMAT = '{{.ID}}|{{.Names}}|{{.Label "veriflow.pool_id"}}|{{.Label "veriflow.owner"}}|{{.State}}'


class PoolState(StrEnum):
    STOPPED = "STOPPED"
    STARTING = "STARTING"
    RUNNING = "RUNNING"
    STOPPING = "STOPPING"


@dataclass(frozen=True)
class TimedExecution:
    result: SandboxResult
    acquire_wait_ms: float
    exec_ms: float
    total_ms: float


@dataclass(frozen=True)
class _Container:
    cid: str
    name: str
    pool_id: str
    owner: str
    state: str


def _owner() -> str:
    # Only consider orphan PIDs from this host and PID namespace.
    ns = Path("/proc/self/ns/pid")
    identity = f"{os.uname().nodename}:{os.getuid()}:{ns.stat().st_ino if ns.exists() else 0}"
    return f"{hashlib.sha256(identity.encode()).hexdigest()[:20]}:{os.getpid()}"


def _dead_owner(owner: str) -> bool:
    host, _, pid = owner.partition(":")
    if host != _owner().partition(":")[0] or not re.fullmatch(r"[1-9]\d{0,8}", pid):
        return False
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return True
    except OSError:
        pass
    return False


class DockerSandboxPool:
    """Keep the number of live single-use containers bounded by the configured size."""

    backend_name = "docker_warm_pool"
    _poll_sec = 5.0
    _run_cli = staticmethod(run_cli)

    def __init__(self, settings: SandboxSettings, *, warm_pool: bool = True):
        self._settings = settings
        self._warm_pool = warm_pool
        self.backend_name = "docker_warm_pool" if warm_pool else "docker_cold"
        self._size = settings.veriflow_sandbox_pool_size
        self.pool_id, self.owner = uuid.uuid4().hex, _owner()
        self.state = PoolState.STOPPED
        self._lock = asyncio.Lock()
        self._idle: deque[str] = deque()
        self._live: set[str] = set()
        self._launching: set[str] = set()
        self._pending_removal: set[str] = set()
        self._jobs: set[asyncio.Task[TimedExecution]] = set()
        self._slots = asyncio.Semaphore(self._size)
        self._available, self._full, self._wake = asyncio.Event(), asyncio.Event(), asyncio.Event()
        self._maintainer: asyncio.Task[None] | None = None

    def _signal(self) -> None:
        stopped = self.state in (PoolState.STOPPING, PoolState.STOPPED)
        for event, condition in (
            (self._available, bool(self._idle)),
            (self._full, len(self._idle) == self._size),
        ):
            if condition or stopped:
                event.set()
            else:
                event.clear()
        SANDBOX_POOL_IDLE.labels(backend=self.backend_name).set(len(self._idle))

    def _flags(self, name: str) -> list[str]:
        s = self._settings
        return [
            "--name",
            name,
            "--label",
            MANAGED_LABEL,
            "--label",
            f"veriflow.pool_id={self.pool_id}",
            "--label",
            f"veriflow.owner={self.owner}",
            "--pull=never",
            "--network=none",
            "--read-only",
            "--tmpfs",
            "/tmp:rw,nosuid,nodev,size=64m,mode=1777",
            "--workdir",
            "/tmp",
            "--memory",
            s.veriflow_sandbox_memory_limit,
            "--memory-swap",
            s.veriflow_sandbox_memory_limit,
            "--cpus",
            str(s.veriflow_sandbox_cpu_limit),
            "--pids-limit",
            str(s.veriflow_sandbox_pids_limit),
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges:true",
            "--user",
            "10001:10001",
            "--init",
        ]

    async def _inventory(self) -> list[_Container]:
        rc, out, _, _ = await self._run_cli(
            ["ps", "-a", "--no-trunc", "--filter", f"label={MANAGED_LABEL}", "--format", _FORMAT],
            timeout_sec=10,
            limit=1024 * 1024,
        )
        rows = [r.split("|") for r in out.splitlines()]
        if rc or any(len(r) != 5 or not re.fullmatch("[0-9a-f]{64}", r[0]) for r in rows):
            raise RuntimeError("Could not verify Docker inventory")
        return [_Container(*r) for r in rows]

    def _mine(self, row: _Container) -> bool:
        return (row.pool_id, row.owner) == (self.pool_id, self.owner)

    async def remaining(self) -> int:
        return sum(self._mine(row) for row in await self._inventory())

    async def _remove(self, cid: str) -> bool:
        rc, _, _, _ = await self._run_cli(["rm", "-f", cid], timeout_sec=10)
        if rc:
            logger.warning("Sandbox removal failed; will reconcile with Docker")
        return rc == 0

    async def reap_orphans(self) -> int:
        """Never delete a sibling's containers on the strength of a shared label."""
        # The inventory may predate a successful retirement or an in-flight launch.
        live_before, launching_before = self._live.copy(), self._launching.copy()
        idle_before = set(self._idle)
        pending = self._pending_removal.copy()
        rows = await self._inventory()
        owned = {r.cid for r in rows if self._mine(r)}
        self._pending_removal.difference_update(pending - owned)
        running = {r.cid for r in rows if self._mine(r) and r.state == "running"}
        for cid in idle_before - running:
            if cid in self._idle:
                live_before.discard(cid)
                self._idle.remove(cid)
                self._live.discard(cid)
                self._signal()
                self._wake.set()
        removed = 0
        for row in rows:
            if self._mine(row):
                if (
                    row.cid in live_before
                    or row.cid in self._live
                    or row.name in launching_before
                    or row.name in self._launching
                ):
                    continue
            elif not (re.fullmatch("[0-9a-f]{32}", row.pool_id) and _dead_owner(row.owner)):
                continue
            if await self._remove(row.cid):
                removed += 1
                self._pending_removal.discard(row.cid)
            elif self._mine(row):
                self._pending_removal.add(row.cid)
        return removed

    async def _cleanup_launch(self, name: str) -> None:
        for row in await self._inventory():
            if row.name == name and self._mine(row):
                await self._retire(row.cid)

    async def _spawn(self) -> str:
        if len(self._live) + len(self._launching) + len(self._pending_removal) >= self._size:
            raise RuntimeError("Container capacity exhausted")
        name = f"veriflow-{self.pool_id[:10]}-{uuid.uuid4().hex[:16]}"
        self._launching.add(name)
        try:
            rc, out, _, _ = await finish(
                self._run_cli(
                    ["run", "-d", *self._flags(name), self._settings.veriflow_sandbox_image],
                    timeout_sec=30,
                )
            )
            cid = out.strip()
            if rc or not re.fullmatch("[0-9a-f]{64}", cid):
                raise RuntimeError(f"Docker sandbox launch failed (exit {rc})")
            self._live.add(cid)
            return cid
        except BaseException:
            # A CLI timeout/cancellation may lose the ID of an already created container.
            await finish(self._cleanup_launch(name))
            raise
        finally:
            self._launching.discard(name)

    async def _retire(self, cid: str) -> bool:
        removed = False
        try:
            removed = await self._remove(cid)
        except (OSError, RuntimeError):
            logger.warning("Docker unavailable during sandbox teardown")
        finally:
            self._live.discard(cid)
            if not removed:
                self._pending_removal.add(cid)
            self._wake.set()
        return removed

    async def _refill(self) -> None:
        if not self._warm_pool:
            return

        async def prepare_slot() -> None:
            self._idle.append(await self._spawn())
            self._signal()

        # Launch only missing slots, expose each as it becomes available, and join
        # all siblings before propagating an error (including partial startup).
        missing = self._size - len(self._live) - len(self._pending_removal)
        results = await asyncio.gather(
            *(prepare_slot() for _ in range(missing)), return_exceptions=True
        )
        for result in results:
            if isinstance(result, BaseException):
                raise result

    async def _maintain(self) -> None:
        next_check = time.monotonic() + self._poll_sec
        while True:
            try:
                async with asyncio.timeout(max(0, next_check - time.monotonic())):
                    await self._wake.wait()
            except TimeoutError:
                pass
            self._wake.clear()
            try:
                if self._pending_removal or time.monotonic() >= next_check:
                    await self.reap_orphans()
                    next_check = time.monotonic() + self._poll_sec
                await self._refill()
            except (OSError, RuntimeError):
                logger.warning("Pool reconciliation failed; retrying")
                await asyncio.sleep(0.5)
                self._wake.set()

    async def start(self) -> None:
        async with self._lock:
            if self.state == PoolState.RUNNING:
                return
            if self.state == PoolState.STOPPING:
                raise RuntimeError("Prior teardown incomplete, retry stop()")
            self.state = PoolState.STARTING
            self._wake.clear()
            self._signal()
            try:
                await self.reap_orphans()
                await self._refill()
                self._maintainer = asyncio.create_task(
                    self._maintain(), name=f"refill-{self.pool_id}"
                )
                self.state = PoolState.RUNNING
            except BaseException:
                await finish(self._shutdown())
                raise

    async def stop(self) -> None:
        await finish(self._stop_locked())

    async def _stop_locked(self) -> None:
        async with self._lock:
            if self.state != PoolState.STOPPED:
                await self._shutdown()

    async def _shutdown(self) -> None:
        self.state = PoolState.STOPPING
        self._signal()
        tasks: list[asyncio.Task[object]] = list(self._jobs)
        if self._maintainer:
            tasks.append(self._maintainer)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._maintainer = None
        self._jobs.clear()
        self._idle.clear()
        self._live.clear()
        self._pending_removal.clear()
        self._signal()
        # Includes containers that reached Docker before cancellation, even if
        # the CLI never returned an ID. Keep STOPPING on unverified shutdown.
        for _ in range(3):
            ids = [r.cid for r in await self._inventory() if self._mine(r)]
            if not ids:
                self.state = PoolState.STOPPED
                return
            await asyncio.gather(*(self._remove(cid) for cid in ids))
        if await self.remaining():
            raise RuntimeError("Sandbox containers remain after teardown")
        self.state = PoolState.STOPPED

    async def health_check(self) -> dict[str, object]:
        try:
            running = {
                r.cid for r in await self._inventory() if self._mine(r) and r.state == "running"
            }
            ready = self.state == PoolState.RUNNING and (
                not self._warm_pool or bool(running & self._live)
            )
            status, version, _, _ = await self._run_cli(
                ["info", "--format", "{{.ServerVersion}}"], timeout_sec=5
            )
        except (OSError, RuntimeError):
            ready, status, version = False, 1, ""
        return {
            "backend": self.backend_name,
            "docker_version": version.strip() if not status else None,
            "docker_error": "Docker unavailable" if status else None,
            "state": self.state.value,
            "ready": ready and not status,
            "pool_idle": len(self._idle),
            "pool_active": len(self._live) - len(self._idle),
            "pool_target": self._size,
            "image": self._settings.veriflow_sandbox_image,
        }

    async def wait_until_full(self, timeout_sec: float = 60) -> None:
        """Keep refill wait out of a steady-state benchmark's request timer."""
        if not self._warm_pool or self.state != PoolState.RUNNING:
            raise RuntimeError("Warm pool is not running")
        await asyncio.wait_for(self._full.wait(), timeout_sec)
        if self.state != PoolState.RUNNING or len(self._idle) != self._size:
            raise RuntimeError("Warm pool stopped before refill")

    async def _acquire(self) -> str:
        if not self._warm_pool:
            return await self._spawn()
        while not self._idle:
            await self._available.wait()
            if self.state != PoolState.RUNNING:
                raise RuntimeError("Pool is stopping")
        cid = self._idle.popleft()
        self._signal()
        return cid

    async def _evaluate(self, cid: str, program: bytes, marker: str, timeout: int) -> SandboxResult:
        rc, out, err, expired = await self._run_cli(
            ["exec", "-i", cid, "python", "-I", "-B", "-u", "-"], data=program, timeout_sec=timeout
        )
        oom = False
        infra = rc == 125
        if expired:
            err = f"TimeoutError: exceeded {timeout}s"
        elif rc:
            status, state, _, _ = await self._run_cli(
                ["inspect", "--format", "{{.State.OOMKilled}} {{.State.Running}}", cid],
                timeout_sec=5,
            )
            oom = rc != 125 and status == 0 and state.strip() in ("true true", "true false")
            infra = infra or status != 0 or (not oom and state.strip() != "false true")
        rc, err = check_completion(rc, err, marker)
        category = classify_failure(err, rc, expired, oom_killed=oom, docker_error=infra)
        return SandboxResult(
            exit_code=rc,
            passed=category == FailureCategory.NONE,
            stdout=out,
            stderr=err,
            timed_out=expired,
            error_category=category,
            container_id=cid,
            backend=self.backend_name,
        )

    async def _run(self, code: str, test_code: str, timeout: int) -> TimedExecution:
        start = time.perf_counter()
        program, marker = prepare_program(code, test_code)
        payload = program.encode()
        before = time.perf_counter()
        slot = False
        cid = ""
        exec_ms = 0.0
        acquired: float | None = None
        retired = True
        try:
            async with asyncio.timeout(timeout):
                await self._slots.acquire()
                slot = True
                cid = await self._acquire()
            acquired = time.perf_counter()
            result = await self._evaluate(cid, payload, marker, timeout)
            exec_ms = (time.perf_counter() - acquired) * 1000
        except (OSError, RuntimeError) as exc:
            if acquired is None:
                acquired = time.perf_counter()
            else:
                exec_ms = (time.perf_counter() - acquired) * 1000
            result = SandboxResult(
                exit_code=-1,
                passed=False,
                error_category=FailureCategory.SANDBOX_ERROR,
                timed_out=isinstance(exc, TimeoutError),
                stderr=f"SandboxError: {type(exc).__name__}",
                container_id=cid,
                backend=self.backend_name,
            )
        finally:
            try:
                if cid:
                    retired = await finish(self._retire(cid))
            finally:
                if slot:
                    self._slots.release()
        if not retired:
            result = SandboxResult(
                exit_code=-1,
                passed=False,
                error_category=FailureCategory.SANDBOX_ERROR,
                stderr="SandboxError: teardown pending",
                container_id=cid,
                backend=self.backend_name,
            )
        total = (time.perf_counter() - start) * 1000
        result.duration_ms = round(total, 3)
        SANDBOX_EXEC_SECONDS.labels(
            backend=self.backend_name,
            outcome="pass" if result.passed else result.error_category.value,
        ).observe(total / 1000)
        return TimedExecution(result, (acquired - before) * 1000, exec_ms, total)

    async def execute_timed(
        self, code: str, test_code: str, timeout_sec: int | None = None
    ) -> TimedExecution:
        if self.state in (PoolState.STOPPED, PoolState.STARTING):
            await self.start()
        if self.state != PoolState.RUNNING:
            raise RuntimeError("Sandbox is stopping")
        timeout = (
            timeout_sec if timeout_sec is not None else self._settings.veriflow_sandbox_timeout_sec
        )
        if timeout <= 0:
            raise ValueError("timeout_sec must be positive")
        job = asyncio.create_task(self._run(code, test_code, timeout))
        self._jobs.add(job)
        try:
            return await job
        finally:
            self._jobs.discard(job)

    async def execute(
        self, code: str, test_code: str, timeout_sec: int | None = None
    ) -> SandboxResult:
        return (await self.execute_timed(code, test_code, timeout_sec)).result
