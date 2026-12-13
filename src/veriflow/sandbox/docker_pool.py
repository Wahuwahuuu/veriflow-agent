"""Hardened Docker Sandbox Pool (Warm Pool + Cold runner + Orphan Reaper).

Production security posture:
- `--network=none` (zero egress / SSRF prevention)
- `--read-only` rootfs + bounded `/tmp` tmpfs (`size=64m`)
- Non-root user (`sandbox`, uid 10001)
- Strict memory, CPU, PIDs quotas (`--memory`, `--cpus`, `--pids-limit`)
- `--cap-drop=ALL` & `--security-opt=no-new-privileges:true`
- Label `veriflow.managed=true` so background Orphan Reaper cleans leaked containers.

Milestone M1 hardens lifecycle recovery, isolation, and Cold/Warm benchmarking.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import time
import uuid
from typing import Any

from veriflow.config import Settings
from veriflow.context.compressor import classify_failure
from veriflow.observability.metrics import SANDBOX_EXEC_SECONDS, SANDBOX_POOL_IDLE
from veriflow.sandbox.base import build_combined_script
from veriflow.schemas import FailureCategory, SandboxResult

logger = logging.getLogger("veriflow.sandbox.docker")

MANAGED_LABEL = "veriflow.managed=true"


class DockerSandboxPool:
    """Pre-warmed Docker container pool implementing `SandboxBackend`."""

    backend_name = "docker_warm_pool"

    def __init__(self, settings: Settings, *, warm_pool: bool = True):
        self._settings = settings
        self._warm_pool = warm_pool
        self._pool: asyncio.Queue[str] = asyncio.Queue(maxsize=settings.veriflow_sandbox_pool_size)
        self._active_ids: set[str] = set()
        self._started = False

    def _hardened_base_flags(self, name: str) -> list[str]:
        s = self._settings
        return [
            "--name",
            name,
            "--label",
            MANAGED_LABEL,
            "--network",
            "none",
            "--read-only",
            "--tmpfs",
            "/tmp:rw,nosuid,size=64m",
            "--memory",
            s.veriflow_sandbox_memory_limit,
            "--memory-swap",
            s.veriflow_sandbox_memory_limit,
            "--cpus",
            str(s.veriflow_sandbox_cpu_limit),
            "--pids-limit",
            str(s.veriflow_sandbox_pids_limit),
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges:true",
            "--user",
            "sandbox",
        ]

    async def _run_cli(
        self, args: list[str], *, timeout_sec: float | None = None
    ) -> tuple[int, str, str, bool]:
        proc = await asyncio.create_subprocess_exec(
            "docker",
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        timed_out = False
        try:
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
        except TimeoutError:
            timed_out = True
            proc.kill()
            stdout_b, stderr_b = await proc.communicate()
        return (
            -9 if timed_out else int(proc.returncode or 0),
            stdout_b.decode("utf-8", errors="replace"),
            stderr_b.decode("utf-8", errors="replace"),
            timed_out,
        )

    async def _spawn_warm_container(self) -> str:
        name = f"veriflow-warm-{uuid.uuid4().hex[:10]}"
        args = ["run", "-d", *self._hardened_base_flags(name), self._settings.veriflow_sandbox_image]
        rc, out, err, _ = await self._run_cli(args, timeout_sec=30.0)
        if rc != 0:
            raise RuntimeError(f"Failed to start warm sandbox container: {err.strip()}")
        self._active_ids.add(name)
        return name

    async def _destroy_container(self, name: str) -> None:
        self._active_ids.discard(name)
        await self._run_cli(["rm", "-f", name], timeout_sec=10.0)

    async def reap_orphans(self) -> int:
        """Remove any leftover `veriflow.managed=true` containers from prior crashes."""
        rc, out, _, _ = await self._run_cli(
            ["ps", "-aq", "--filter", f"label={MANAGED_LABEL}"], timeout_sec=10.0
        )
        if rc != 0 or not out.strip():
            return 0
        ids = [line.strip() for line in out.splitlines() if line.strip()]
        await self._run_cli(["rm", "-f", *ids], timeout_sec=20.0)
        logger.info("Reaped orphan sandbox containers", extra={"extra_fields": {"count": len(ids)}})
        return len(ids)

    async def start(self) -> None:
        if self._started:
            return
        await self.reap_orphans()
        if self._warm_pool:
            for _ in range(self._settings.veriflow_sandbox_pool_size):
                cname = await self._spawn_warm_container()
                await self._pool.put(cname)
            SANDBOX_POOL_IDLE.labels(backend=self.backend_name).set(self._pool.qsize())
        self._started = True

    async def stop(self) -> None:
        while not self._pool.empty():
            cname = self._pool.get_nowait()
            await self._destroy_container(cname)
        for cname in list(self._active_ids):
            await self._destroy_container(cname)
        SANDBOX_POOL_IDLE.labels(backend=self.backend_name).set(0)
        self._started = False

    async def health_check(self) -> dict[str, Any]:
        rc, out, err, _ = await self._run_cli(["info", "--format", "{{.ServerVersion}}"], timeout_sec=5.0)
        return {
            "backend": self.backend_name,
            "ready": rc == 0 and self._started,
            "docker_version": out.strip() if rc == 0 else None,
            "docker_error": err.strip() if rc != 0 else None,
            "pool_idle": self._pool.qsize(),
            "pool_target": self._settings.veriflow_sandbox_pool_size,
            "image": self._settings.veriflow_sandbox_image,
        }

    async def execute(
        self,
        code: str,
        test_code: str,
        timeout_sec: int | None = None,
    ) -> SandboxResult:
        effective_timeout = timeout_sec or self._settings.veriflow_sandbox_timeout_sec
        combined = build_combined_script(code, test_code)
        payload_b64 = base64.b64encode(combined.encode("utf-8")).decode("ascii")

        if not self._warm_pool:
            return await self._execute_cold(payload_b64, effective_timeout)
        return await self._execute_warm(payload_b64, effective_timeout)

    async def _execute_cold(self, payload_b64: str, timeout_sec: int) -> SandboxResult:
        name = f"veriflow-cold-{uuid.uuid4().hex[:10]}"
        cmd = (
            "python -c \"import base64, pathlib; "
            f"pathlib.Path('/tmp/eval.py').write_bytes(base64.b64decode('{payload_b64}'))\" "
            "&& python /tmp/eval.py"
        )
        t0 = time.perf_counter()
        rc, out, err, timed_out = await self._run_cli(
            [
                "run",
                "--rm",
                *self._hardened_base_flags(name),
                self._settings.veriflow_sandbox_image,
                "sh",
                "-c",
                cmd,
            ],
            timeout_sec=float(timeout_sec),
        )
        if timed_out:
            await self._destroy_container(name)
            err = f"TimeoutError: Cold container exceeded {timeout_sec}s\n{err}"
        duration_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        passed = (not timed_out) and rc == 0
        category = classify_failure(err, rc, timed_out)
        SANDBOX_EXEC_SECONDS.labels(
            backend="docker_cold", outcome="pass" if passed else category.value
        ).observe(duration_ms / 1000.0)
        return SandboxResult(
            exit_code=rc,
            passed=passed,
            stdout=out,
            stderr=err,
            duration_ms=duration_ms,
            timed_out=timed_out,
            error_category=category,
            container_id=name,
            backend="docker_cold",
        )

    async def _execute_warm(self, payload_b64: str, timeout_sec: int) -> SandboxResult:
        if not self._started:
            await self.start()

        cname = await self._pool.get()
        SANDBOX_POOL_IDLE.labels(backend=self.backend_name).set(self._pool.qsize())
        job_dir = f"/tmp/job_{uuid.uuid4().hex[:8]}"
        cmd = (
            f"mkdir -p {job_dir} && "
            f"python -c \"import base64, pathlib; "
            f"pathlib.Path('{job_dir}/eval.py').write_bytes(base64.b64decode('{payload_b64}'))\" && "
            f"python {job_dir}/eval.py"
        )
        t0 = time.perf_counter()
        poisoned = False
        try:
            rc, out, err, timed_out = await self._run_cli(
                ["exec", cname, "sh", "-c", cmd], timeout_sec=float(timeout_sec)
            )
            if timed_out or rc == 137:
                poisoned = True
                if timed_out:
                    err = f"TimeoutError: Warm container exceeded {timeout_sec}s\n{err}"
            else:
                # Wipe per-job workspace before returning container to pool
                clean_rc, _, _, _ = await self._run_cli(
                    ["exec", cname, "rm", "-rf", job_dir], timeout_sec=5.0
                )
                if clean_rc != 0:
                    poisoned = True
        except Exception as exc:
            poisoned = True
            return SandboxResult(
                exit_code=-1,
                passed=False,
                stderr=f"SandboxError: {exc}",
                duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                error_category=FailureCategory.SANDBOX_ERROR,
                container_id=cname,
                backend=self.backend_name,
            )
        finally:
            if poisoned:
                await self._destroy_container(cname)
                try:
                    replacement = await self._spawn_warm_container()
                    await self._pool.put(replacement)
                except Exception:
                    logger.exception("Failed to replace poisoned warm container")
            else:
                await self._pool.put(cname)
            SANDBOX_POOL_IDLE.labels(backend=self.backend_name).set(self._pool.qsize())

        duration_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        passed = (not timed_out) and rc == 0
        category = classify_failure(err, rc, timed_out)
        SANDBOX_EXEC_SECONDS.labels(
            backend=self.backend_name, outcome="pass" if passed else category.value
        ).observe(duration_ms / 1000.0)
        return SandboxResult(
            exit_code=rc,
            passed=passed,
            stdout=out,
            stderr=err,
            duration_ms=duration_ms,
            timed_out=timed_out,
            error_category=category,
            container_id=cname,
            backend=self.backend_name,
        )
