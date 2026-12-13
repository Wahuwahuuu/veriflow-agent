"""Gate 1. Publish only deterministic metadata, after verified container teardown."""

from __future__ import annotations

import asyncio
import hashlib
import json
import tempfile
from collections import Counter
from pathlib import Path

from veriflow.config import SandboxSettings
from veriflow.eval.dataset import (
    DATASET,
    PARQUET_SHA256,
    REVISION,
    SEED,
    SPLIT,
    filter_zero_noise_tasks,
    is_core_lib_compatible,
    load_bigcodebench_hard,
    primary_library,
    split_evolution_heldout,
)
from veriflow.protocols import SandboxBackend
from veriflow.sandbox.docker_pool import DockerSandboxPool
from veriflow.schemas import BenchmarkTask, FailureCategory

MIN_VERIFIED = 60
OUTPUT = Path("data/bcb_hard_manifest.json")


class GateError(RuntimeError):
    def __init__(self, funnel: dict[str, object]):
        super().__init__("Reference gate failed")
        self.funnel = funnel


def _metadata(task: BenchmarkTask) -> dict[str, object]:
    # An explicit allowlist avoids serializing any present or future task content.
    return {"task_id": task.task_id, "libs": task.libs, "primary_lib": primary_library(task)}


async def verify_manifest(
    tasks: list[BenchmarkTask],
    sandbox: SandboxBackend,
    *,
    concurrency: int,
) -> dict[str, object]:
    eligible = [t for t in tasks if is_core_lib_compatible(t.libs)]
    failures: Counter[FailureCategory] = Counter()
    verified, dropped = await filter_zero_noise_tasks(
        eligible,
        sandbox,
        concurrency=concurrency,
        failures=failures,
    )
    funnel: dict[str, object] = {
        "loaded": len(tasks),
        "unsupported": len(tasks) - len(eligible),
        "eligible": len(eligible),
        "failed": len(dropped),
        "failure_categories": dict(sorted(failures.items())),
        "N_verified": len(verified),
        "minimum": MIN_VERIFIED,
    }
    if len(verified) < MIN_VERIFIED or failures[FailureCategory.SANDBOX_ERROR]:
        raise GateError(funnel)

    evolution, held_out = split_evolution_heldout(verified)
    left, right = {t.task_id for t in evolution}, {t.task_id for t in held_out}
    reserve = [t for t in verified if t.task_id not in left | right]
    if (
        left & right
        or len(left) != len(right)
        or len(left) * 2 + len(verified) % 2 != len(verified)
    ):
        raise GateError(funnel)
    funnel.update(evolution=len(evolution), held_out=len(held_out), reserve=len(reserve))
    return {
        "dataset": DATASET,
        "split": SPLIT,
        "revision": REVISION,
        "parquet_sha256": PARQUET_SHA256,
        "seed": SEED,
        "python": "3.11",
        "funnel": funnel,
        "evolution": [_metadata(t) for t in evolution],
        "held_out": [_metadata(t) for t in held_out],
        "reserve": [_metadata(t) for t in reserve],
    }


def publish(manifest: dict[str, object], path: Path) -> str:
    data = (json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode()
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
        tmp = Path(file.name)
        try:
            file.write(data)
            file.close()
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)
    return hashlib.sha256(data).hexdigest()


async def build() -> None:
    settings = SandboxSettings()
    tasks = load_bigcodebench_hard(core_libs_only=False)
    pool = DockerSandboxPool(settings)
    try:
        await pool.start()
        manifest = await verify_manifest(
            tasks, pool, concurrency=settings.veriflow_sandbox_pool_size
        )
    finally:
        await pool.stop()
    leaks = await pool.remaining()
    if leaks:
        raise RuntimeError("Pool teardown failed")
    digest = publish(manifest, OUTPUT)
    print(
        json.dumps(
            {"funnel": manifest["funnel"], "leaked_containers": leaks, "manifest_sha256": digest},
            indent=2,
        )
    )


if __name__ == "__main__":
    try:
        asyncio.run(build())
    except GateError as exc:
        print(json.dumps({"status": "HALT", "funnel": exc.funnel}, indent=2))
        raise SystemExit(1) from None
    except Exception as exc:
        # Never echo a URL, source row, raw diagnostic or provider configuration.
        raise SystemExit(f"HALT before publication ({type(exc).__name__})") from None
