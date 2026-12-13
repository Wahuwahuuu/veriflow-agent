"""Immutable M5-B registration. Materialization is a separate step after registration."""

from __future__ import annotations

import hashlib
import io
import json
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from veriflow.eval.catalog import MANIFEST, MANIFEST_SHA256, SIZE, TaskCatalog, verified_bytes
from veriflow.eval.dataset import DATASET, PARQUET_SHA256, REVISION, SPLIT
from veriflow.eval.report import require
from veriflow.llm.prompts import MEMORY_BYTES
from veriflow.rsi.artifacts import dump
from veriflow.rsi.plan import IMAGE
from veriflow.rsi.retriever import MIN_RERANK_SCORE
from veriflow.schemas import BenchmarkTask, DatasetSplit, RunMode, RunRecord

ROOT = Path("outputs/m5/m5b-blind")
ANCHOR = "01831a7bfa8b7d1155b2a5f09d58fd6a2b429158"
GATE_ID = "gate-839c24e800f34fc70337"
AUDIT_SHA = "adcbeced3152f1ee38738971d1308d6aaaa9c348ab0c73cfffebe93dbcf06d8c"
SHADOW = "SHADOW_REJECTED_NOT_PROMOTED"
BANKS = {
    "naive-v1": "a62a238b0e5a45edda74932be5b8cd0fc17d9e5311788a5e602e509e2040e2a6",
    SHADOW: "036b25ad92b9a85a8f4b20ea5e6a6222bf97d9d0b557e5a3c3b221b269f0915a",
}
ARMS = (
    ("zero", RunMode.ZERO_SHOT, "v0", "Zero-shot"),
    ("production", RunMode.HARNESS, "v0", "Harness / Production Gated RSI = v0"),
    ("naive", RunMode.NAIVE_MEMORY, "naive-v1", "Naive Memory"),
    ("shadow", RunMode.GATED_RSI, SHADOW, "Shadow Counterfactual: Gate-Rejected m5a-v2"),
)
CALLS = 882
USD = 2.60
BATCH = 10


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def digest(value: object) -> str:
    return sha(json.dumps(value, sort_keys=True, allow_nan=False).encode())


def registration() -> dict[str, Any]:
    """This step binds the complete manifest as bytes, without decoding any item."""
    require(
        subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip() == ANCHOR,
        "Anchor changed",
    )
    subprocess.run(
        [
            "git",
            "diff",
            "--exit-code",
            "--quiet",
            "HEAD",
            "--",
            "src",
            "scripts",
            "sql",
            "pyproject.toml",
            "uv.lock",
            "data/bcb_hard_manifest.json",
        ],
        check=True,
    )
    verified_bytes(MANIFEST, MANIFEST_SHA256)
    scripts = [
        Path("scripts/run_blind.py"),
        Path("sql/schema.sql"),
        Path("uv.lock"),
        Path("pyproject.toml"),
    ]
    paths = sorted([*scripts, *Path("src/veriflow").rglob("*.py")])
    require(not any(f.is_symlink() for f in paths), "Unsafe source")
    bundle = {f.as_posix(): sha(f.read_bytes()) for f in paths}
    models = dict(
        generator="qwen-plus",
        self_test="qwen-plus",
        repair="qwen-plus",
        embedding="text-embedding-v4",
        reranker="qwen3-rerank",
        temperature=0,
        thinking=False,
        fallback=False,
        sdk_retries=0,
        attempts=1,
        max_output=2048,
    )
    return dict(
        anchor=ANCHOR,
        runtime_sha256=digest(bundle),
        prompts_sha256=bundle["src/veriflow/llm/prompts.py"],
        manifest_sha256=MANIFEST_SHA256,
        dataset=DATASET,
        revision=REVISION,
        parquet_sha256=PARQUET_SHA256,
        split=DatasetSplit.HELD_OUT.value,
        size=SIZE,
        order="manifest order; rotate first arm by position modulo four",
        image=IMAGE,
        models=models,
        model_sha256=digest(models),
        max_steps=4,
        concurrency=2,
        task_tokens=16000,
        task_usd=0.10,
        max_calls=CALLS,
        max_usd=USD,
        sandbox=dict(pool=4, cpu=1, memory="512m", pids=64, timeout=15),
        audit=GATE_ID,
        audit_sha256=AUDIT_SHA,
        verdict="rejected",
        production="v0",
        banks=dict(BANKS),
        bank_sizes={"naive-v1": 33, SHADOW: 22},
        shadow_origin="m5a-v2",
        shadow_promotable=False,
        score_release="196/196; purge private checkpoint payloads",
        arms=[
            dict(run_id="m5b-" + slug, mode=mode.value, version=tag, label=label)
            for slug, mode, tag, label in ARMS
        ],
        retrieval=dict(
            naive="lexical and tags",
            depth=12,
            weights=[35, 35, 20, 10],
            fusion=[70, 30],
            minimum=MIN_RERANK_SCORE,
            domain="zip required and specialist overlap",
            batch=BATCH,
            top_k=3,
            memory_bytes=MEMORY_BYTES,
        ),
        read_only=True,
        distill=False,
        report="aggregate only after all four arms, six paired comparisons",
        latency="nearest-rank P95 solving and scoring, excluding separately timed retrieval",
        attribution="shadow retrieval charges included in arm total",
    )


def check_file(path: Path, expected: dict[str, Any]) -> None:
    require(
        path.is_file() and not path.is_symlink() and json.loads(path.read_bytes()) == expected,
        "Frozen configuration mismatch",
    )


def membership() -> dict[str, list[str]]:
    meta = json.loads(verified_bytes(MANIFEST, MANIFEST_SHA256))
    require(
        (meta["dataset"], meta["split"], meta["revision"], meta["parquet_sha256"])
        == (DATASET, SPLIT, REVISION, PARQUET_SHA256),
        "Source mismatch",
    )
    held = meta["held_out"]
    ids = {r["task_id"]: r["libs"] for r in held}
    other = {r["task_id"] for r in meta["evolution"] + meta["reserve"]}
    require(
        len(ids) == len(held) == SIZE
        and len(meta["evolution"]) == SIZE
        and not ids.keys() & other
        and all(re.fullmatch(r"BigCodeBench/[0-9]+", tid) for tid in ids),
        "Invalid blind population",
    )
    return ids


def project(source: bytes, target: Path, ids: dict[str, list[str]]) -> None:
    """Only the allowed columns of the registered split. Test bytes stay opaque."""
    require(
        sha(source) == PARQUET_SHA256 and not target.exists(),
        "Source mismatch or existing projection",
    )
    import pyarrow as pa
    import pyarrow.parquet as pq

    table = pq.read_table(
        io.BytesIO(source),
        columns=["task_id", "entry_point", "instruct_prompt", "test"],
        filters=[("task_id", "in", list(ids))],
        use_threads=False,
    )
    require(
        len(table) == len(ids) and set(table["task_id"].to_pylist()) == ids.keys(),
        "Incomplete blind projection",
    )
    with tempfile.TemporaryDirectory(dir=target.parent) as t:
        shard = Path(t) / "held"
        private = shard / "private"
        private.mkdir(parents=True, mode=0o700)
        rows = {}
        for row, blob in zip(
            table.drop(["test"]).to_pylist(), table["test"].cast(pa.binary()), strict=True
        ):
            tid = row.pop("task_id")
            data = blob.as_py()
            require(
                bool(data)
                and row["entry_point"] == "task_func"
                and bool(row["instruct_prompt"].strip()),
                "Invalid source",
            )
            key = sha(data)
            (private / key).write_bytes(data)
            rows[tid] = {**row, "suite_sha256": key}
        dump(shard / "public.json", rows)
        shard.rename(target)


class BlindCatalog(TaskCatalog):
    """Not mounted by the API, worker, evolution scripts or general-purpose runner."""

    def __init__(self, shard: Path, ids: dict[str, list[str]], checksum: str):
        super().__init__(shard)
        rows = json.loads(verified_bytes(shard / "public.json", checksum))
        require(set(rows) == ids.keys() and len(rows) == SIZE, "Wrong projection")
        for tid, tags in ids.items():
            row = rows[tid]
            key = row["suite_sha256"]
            require(
                set(row) == {"instruct_prompt", "entry_point", "suite_sha256"}
                and re.fullmatch("[a-f0-9]{64}", key) is not None,
                "Unsafe fields",
            )
            self._public[tid] = BenchmarkTask(
                task_id=tid,
                split=DatasetSplit.HELD_OUT,
                libs=tags,
                entry_point=row["entry_point"],
                instruct_prompt=row["instruct_prompt"],
                hidden_test="",
            )
            self._digests[tid] = key

    def select(
        self, split: DatasetSplit, ids: list[str] | None = None, *, limit: int | None = None
    ) -> list[BenchmarkTask]:
        require(
            split == DatasetSplit.HELD_OUT and ids is None and limit is None,
            "Only the entire registered population is available",
        )
        return [t.model_copy(deep=True) for t in self._public.values()]

    def suite_ref(self, task: BenchmarkTask) -> tuple[Path, str]:
        require(
            task.split == DatasetSplit.HELD_OUT and self._public.get(task.task_id) == task,
            "Unregistered task",
        )
        key = self._digests[task.task_id]
        self.verified_suites += 1
        return self._shard / "private" / key, key


def runs(tasks: list[BenchmarkTask], policy: str) -> list[RunRecord]:
    ids = [t.task_id for t in tasks]
    require(
        len(ids) == SIZE
        and len(ids) == len(set(ids))
        and all(t.split == DatasetSplit.HELD_OUT for t in tasks),
        "Invalid blind cohort",
    )
    return [
        RunRecord(
            run_id="m5b-" + slug,
            mode=mode,
            dataset_split=DatasetSplit.HELD_OUT,
            model_name="qwen-plus",
            rsi_version=tag,
            config_json=dict(
                policy_sha256=policy,
                sealed=True,
                task_ids=ids,
                max_steps=4,
                arm=label,
                banks=BANKS,
                gate_id=GATE_ID,
                production="v0",
                dispatch="experiment",
            ),
        )
        for slug, mode, tag, label in ARMS
    ]


def schedule(
    records: list[RunRecord], tasks: list[BenchmarkTask]
) -> list[tuple[RunRecord, BenchmarkTask]]:
    require(len(records) == 4 and len({r.run_id for r in records}) == 4, "Four arms required")
    return [(records[(i + k) % 4], task) for i, task in enumerate(tasks) for k in range(4)]
