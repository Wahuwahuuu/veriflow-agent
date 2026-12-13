"""Offline smoke tasks and the frozen EVOLUTION-only projection of BigCodeBench-Hard."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from veriflow.eval.dataset import (
    DATASET,
    PARQUET_SHA256,
    REVISION,
    SPLIT,
    get_builtin_smoke_tasks,
)
from veriflow.schemas import BenchmarkTask, DatasetSplit, RunMode

MANIFEST = Path("data/bcb_hard_manifest.json")
MANIFEST_SHA256 = "befa8fea23f7351cd1f3f86d0671bd22e37cb7a32fc3755821b01166c60120db"
SHARD = Path("data/m4/evolution")
SHARD_SHA256 = "2c7ec986eb413c2c3a06fb85479760d5b71235de45f0934be87f77559b34166a"
SIZE = 49


def verified_bytes(path: Path, digest: str) -> bytes:
    if path.is_symlink() or not path.is_file():
        raise ValueError("Missing or unsafe evaluation artifact")
    payload = path.read_bytes()
    if hashlib.sha256(payload).hexdigest() != digest:
        raise ValueError("Evaluation artifact digest mismatch")
    return payload


def evolution_ids() -> dict[str, list[str]]:
    """The signed-off manifest digest pins membership and order. No other split is queried."""
    data = json.loads(verified_bytes(MANIFEST, MANIFEST_SHA256))
    expected = (DATASET, SPLIT, REVISION, PARQUET_SHA256)
    if tuple(data[k] for k in ("dataset", "split", "revision", "parquet_sha256")) != expected:
        raise ValueError("Unpinned data source")
    rows = data["evolution"]
    allowed = {r["task_id"]: r["libs"] for r in rows}
    if len(rows) != SIZE or len(allowed) != SIZE:
        raise ValueError("Incomplete or duplicate evolution IDs")
    return allowed


def check_mode(split: DatasetSplit, mode: RunMode) -> None:
    if split == DatasetSplit.HELD_OUT or (
        split == DatasetSplit.EVOLUTION and mode not in (RunMode.ZERO_SHOT, RunMode.HARNESS)
    ):
        raise ValueError("Unavailable evaluation mode or split")


def evolution_rows() -> list[dict[str, Any]]:
    """Read just the authenticated EVOLUTION prefix of the frozen M4 manifest."""
    if MANIFEST.is_symlink() or not MANIFEST.is_file():
        raise ValueError("Unsafe manifest")
    with MANIFEST.open("rb", buffering=0) as source:
        prefix = source.read(8247)
    if (
        hashlib.sha256(prefix).hexdigest()
        != "ceeb6d189481ebfca3cfb74d1b878f68a96db9ee13ad321db855eaabc90e5e54"
    ):
        raise ValueError("M4 evolution prefix changed")
    data = json.loads(prefix[:-2] + b"}")
    rows: list[dict[str, Any]] = data["evolution"]
    if len(rows) != SIZE or len({r["task_id"] for r in rows}) != SIZE:
        raise ValueError("Invalid EVOLUTION prefix")
    return rows


class TaskCatalog:
    """Neither API nor worker needs PyArrow, internet access or a decoded test suite."""

    def __init__(self, shard: Path = SHARD, *, cycle: bool = False) -> None:
        self.cycle = cycle
        self.verified_suites = 0
        self._shard = shard
        self._public: dict[str, BenchmarkTask] = {}
        self._digests: dict[str, str] = {}

    def _load(self) -> None:
        allowed = (
            {r["task_id"]: r["libs"] for r in evolution_rows()} if self.cycle else evolution_ids()
        )
        rows: dict[str, Any] = json.loads(verified_bytes(self._shard / "public.json", SHARD_SHA256))
        if set(rows) != set(allowed):
            raise ValueError("Evolution projection differs from manifest")
        tasks = {}
        for tid, libs in allowed.items():
            row = rows[tid]
            tasks[tid] = BenchmarkTask(
                task_id=tid,
                split=DatasetSplit.EVOLUTION,
                libs=libs,
                instruct_prompt=row["instruct_prompt"],
                entry_point=row["entry_point"],
                hidden_test="",
            )
        self._digests = {k: row["suite_sha256"] for k, row in rows.items()}
        self._public = tasks

    def select(
        self, split: DatasetSplit, ids: list[str] | None = None, *, limit: int | None = None
    ) -> list[BenchmarkTask]:
        if split == DatasetSplit.SMOKE:
            tasks = {t.task_id: t for t in get_builtin_smoke_tasks()}
        elif split == DatasetSplit.EVOLUTION:
            if not self._public:
                self._load()
            tasks = self._public
        else:
            raise ValueError("Split sealed for blind evaluation")
        selected = list(tasks)[:limit] if ids is None else ids
        if not selected or len(set(selected)) != len(selected) or not set(selected) <= tasks.keys():
            raise ValueError("Empty, duplicate, unknown or cross-split task IDs")
        return [tasks[k].model_copy(deep=True) for k in selected]

    def suite_ref(self, task: BenchmarkTask) -> tuple[Path, str]:
        if task.split != DatasetSplit.EVOLUTION or self._public.get(task.task_id) != task:
            raise ValueError("Unverified blind task")
        digest = self._digests[task.task_id]
        self.verified_suites += 1
        return self._shard / "private" / digest, digest
