"""Local subprocess sandbox fallback for zero-daemon development & CI.

SECURITY WARNING:
This backend is intended ONLY for local dev/CI when Docker/OrbStack is unavailable.
It scrubs ALL host environment variables (preventing API key leakage into child code),
runs in an isolated temp directory, and enforces hard process-group SIGKILL timeouts.
Production runs MUST use `DockerSandboxPool` (`VERIFLOW_SANDBOX_BACKEND=docker`).
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import sys
import tempfile
import time

from veriflow.context.compressor import classify_failure
from veriflow.observability.metrics import SANDBOX_EXEC_SECONDS, SANDBOX_POOL_IDLE
from veriflow.sandbox.base import check_completion, prepare_program
from veriflow.schemas import SandboxResult


class LocalSubprocessSandbox:
    """Scrubbed-env isolated subprocess runner implementing `SandboxBackend`."""

    backend_name = "local_subprocess_dev"

    def __init__(self, *, default_timeout_sec: int = 15, python_executable: str | None = None):
        self._timeout_sec = default_timeout_sec
        self._python = python_executable or sys.executable

    async def start(self) -> None:
        SANDBOX_POOL_IDLE.labels(backend=self.backend_name).set(1)

    async def stop(self) -> None:
        SANDBOX_POOL_IDLE.labels(backend=self.backend_name).set(0)

    async def health_check(self) -> dict[str, object]:
        return {
            "backend": self.backend_name,
            "ready": True,
            "warning": "DEV/CI fallback only — use DockerSandboxPool in production",
        }

    async def execute(
        self,
        code: str,
        test_code: str,
        timeout_sec: int | None = None,
    ) -> SandboxResult:
        effective_timeout = timeout_sec or self._timeout_sec
        combined, marker = prepare_program(code, test_code)
        t0 = time.perf_counter()

        with tempfile.TemporaryDirectory(prefix="veriflow_local_") as tmpdir:
            # Strictly scrubbed env: NEVER inherit *_API_KEY or arbitrary host secrets
            safe_env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": tmpdir,
                "TMPDIR": tmpdir,
                "PYTHONDONTWRITEBYTECODE": "1",
                "PYTHONUNBUFFERED": "1",
                "MPLBACKEND": "Agg",
            }

            proc = await asyncio.create_subprocess_exec(
                self._python,
                "-I",
                "-B",
                "-u",
                "-",
                stdin=asyncio.subprocess.PIPE,
                cwd=tmpdir,
                env=safe_env,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )

            timed_out = False
            try:
                stdout_b, stderr_b = await asyncio.wait_for(
                    proc.communicate(combined.encode()), timeout=effective_timeout
                )
            except TimeoutError:
                timed_out = True
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                stdout_b, stderr_b = await proc.communicate()

        duration_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        exit_code = -9 if timed_out else int(proc.returncode or 0)
        stdout = stdout_b.decode("utf-8", errors="replace")
        stderr = stderr_b.decode("utf-8", errors="replace")
        if timed_out:
            stderr = f"TimeoutError: Sandbox execution exceeded {effective_timeout}s\n{stderr}"

        exit_code, stderr = check_completion(exit_code, stderr, marker)
        passed = (not timed_out) and exit_code == 0
        category = classify_failure(stderr, exit_code, timed_out)
        SANDBOX_EXEC_SECONDS.labels(
            backend=self.backend_name, outcome="pass" if passed else category.value
        ).observe(duration_ms / 1000.0)

        return SandboxResult(
            exit_code=exit_code,
            passed=passed,
            stdout=stdout,
            stderr=stderr,
            duration_ms=duration_ms,
            timed_out=timed_out,
            error_category=category,
            container_id="local-subprocess",
            backend=self.backend_name,
        )
