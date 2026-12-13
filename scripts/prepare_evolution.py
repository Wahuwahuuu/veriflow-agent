"""Project the pinned source once. Only EVOLUTION rows survive into the cache."""

from __future__ import annotations

import hashlib
import io
import json
import os
import tempfile
from pathlib import Path

from veriflow.eval.catalog import SHARD, SHARD_SHA256, evolution_ids, verified_bytes
from veriflow.eval.dataset import PARQUET_SHA256, REVISION, _download_parquet


def prepare(source: bytes, target: Path = SHARD) -> str:
    if hashlib.sha256(source).hexdigest() != PARQUET_SHA256:
        raise ValueError("Unexpected Parquet checksum")
    import pyarrow as pa
    import pyarrow.parquet as pq

    allowed = evolution_ids()
    table = pq.read_table(
        io.BytesIO(source),
        columns=["task_id", "entry_point", "instruct_prompt", "test"],
        filters=[("task_id", "in", list(allowed))],
        use_threads=False,
    )
    ids = table["task_id"].to_pylist()
    if len(ids) != len(allowed) or set(ids) != set(allowed):
        raise ValueError("Incomplete or duplicate EVOLUTION projection")
    # Copy only the selected binary payloads. Decoding is deferred to blind_verify.
    blobs = table["test"].cast(pa.binary())
    specs = table.drop(["test"]).to_pylist()
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as folder:
        tmp = Path(folder) / "projection"
        private = tmp / "private"
        private.mkdir(parents=True, mode=0o700)
        rows = {}
        for spec, blob in zip(specs, blobs, strict=True):
            tid = spec.pop("task_id")
            payload = blob.as_py()
            if (
                not payload
                or not spec["instruct_prompt"].strip()
                or not spec["entry_point"].isidentifier()
            ):
                raise ValueError("Incomplete task")
            digest = hashlib.sha256(payload).hexdigest()
            (private / digest).write_bytes(payload)
            rows[tid] = {**spec, "suite_sha256": digest}
        data = json.dumps(rows, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
        checksum = hashlib.sha256(data).hexdigest()
        if checksum != SHARD_SHA256:
            raise ValueError("Projection digest mismatch")
        (tmp / "public.json").write_bytes(data)
        tmp.rename(target)
    return checksum


def main() -> None:
    os.umask(0o077)
    if SHARD.exists():
        verified_bytes(SHARD / "public.json", SHARD_SHA256)
    else:
        prepare(_download_parquet())
    print(f"revision={REVISION} parquet={PARQUET_SHA256}")
    print(f"EVOLUTION={len(evolution_ids())} public_sha256={SHARD_SHA256}")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        raise SystemExit(f"Projection halted ({type(exc).__name__})") from None
