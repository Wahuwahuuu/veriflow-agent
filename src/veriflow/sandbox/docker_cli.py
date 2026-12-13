"""Small async Docker CLI adapter. Never put program text in argv or logs."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Awaitable
from contextlib import suppress
from typing import TypeVar

OUTPUT_LIMIT = 64 * 1024  # bytes per stream, including truncation notice
_TRUNCATED = b"\n...[output truncated]...\n"
T = TypeVar("T")


async def finish(work: Awaitable[T]) -> T:  # noqa: UP047 - retain Python 3.11 support
    """Finish an ownership transfer or teardown even on repeated cancellation."""
    task = asyncio.ensure_future(work)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            with suppress(asyncio.CancelledError):
                await asyncio.shield(task)
        if not task.cancelled():
            task.exception()
        raise


async def _drain(stream: asyncio.StreamReader, limit: int) -> str:
    # Preserve both the opening diagnostic and the last exception / verdict.
    head, tail = bytearray(), bytearray()
    half = limit // 2
    truncated = False
    while chunk := await stream.read(16384):
        take = min(half - len(head), len(chunk))
        head.extend(chunk[:take])
        tail.extend(chunk[take:])
        if len(tail) > limit - half:
            truncated = True
            del tail[: len(tail) - (limit - half)]
    if truncated:
        head.extend(_TRUNCATED)
        del tail[: len(_TRUNCATED)]
    # Drop invalid or split multibyte fragments so re-encoding never exceeds the cap.
    return (head + tail).decode("utf-8", errors="ignore")


async def _feed(stream: asyncio.StreamWriter, data: bytes) -> None:
    with suppress(BrokenPipeError, ConnectionResetError):
        stream.write(data)
        await stream.drain()
        stream.close()
        await stream.wait_closed()


async def run_cli(
    args: list[str], *, timeout_sec: float, data: bytes = b"", limit: int = OUTPUT_LIMIT
) -> tuple[int, str, str, bool]:
    # Keep Docker's normal local socket discovery, but no inherited provider credentials.
    env = {
        k: os.environ[k]
        for k in ("PATH", "HOME", "DOCKER_HOST", "DOCKER_CONTEXT", "XDG_RUNTIME_DIR")
        if k in os.environ
    }
    pipe = asyncio.subprocess.PIPE
    proc = await asyncio.create_subprocess_exec(
        "docker",
        *args,
        stdin=pipe,
        stdout=pipe,
        stderr=pipe,
        env=env,
    )
    assert proc.stdin and proc.stdout and proc.stderr
    io = asyncio.gather(
        _drain(proc.stdout, limit),
        _drain(proc.stderr, limit),
        _feed(proc.stdin, data),
        proc.wait(),
        return_exceptions=True,
    )
    timed_out = False
    try:
        await asyncio.wait_for(asyncio.shield(io), timeout_sec)
    except TimeoutError:
        timed_out = True
    finally:
        if proc.returncode is None:
            with suppress(ProcessLookupError):
                proc.kill()
        await finish(io)
    out, err, _, rc = io.result()
    if not isinstance(out, str) or not isinstance(err, str) or not isinstance(rc, int):
        raise RuntimeError("Docker CLI stream failed")
    return (-9 if timed_out else rc), out, err, timed_out
