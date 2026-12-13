"""Atomic local audit files and read-only verification of the preceding allowance."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

from veriflow.eval.catalog import verified_bytes
from veriflow.llm.budget import V1_SPENT

V1_LEDGERS = {
    "distill.db": "df709a14e106f1c17ec778083f20fdfe22954517f572ec85f9df92e5650b4c7d",
    "calibration.db": "7ebc115db1b5e0f0d2f3ec45a91c5e8f9207b710c6d9e4b641c18f0d2c841e84",
}


def verify_previous(root: Path) -> None:
    if root.is_symlink() or (root / "gate.db").exists():
        raise ValueError("Unexpected prior run or gate charges")
    calls = micros = 0
    for name, digest in V1_LEDGERS.items():
        path = root / name
        verified_bytes(path, digest)
        with closing(
            sqlite3.connect(path.absolute().as_uri() + "?mode=ro&immutable=1", uri=True)
        ) as db:
            n, amount, pending = db.execute(
                "SELECT count(*),sum(cost_micros),count(*) FILTER(WHERE state<>'SETTLED') FROM charges"
            ).fetchone()
        if pending:
            raise ValueError("Unsettled prior charges")
        calls += n
        micros += amount
    if (calls, micros) != V1_SPENT:
        raise ValueError("Prior consumption differs from allocation")


def dump(path: Path, value: object) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(value, sort_keys=True, indent=2, allow_nan=False) + "\n")
    tmp.replace(path)
