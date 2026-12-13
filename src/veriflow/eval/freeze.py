"""Verify a four-arm declaration without reading, selecting or running a benchmark task."""

from __future__ import annotations

import hashlib
import json
import re

from veriflow.protocols import ExperienceStore
from veriflow.schemas import DatasetSplit, RunMode, RunRecord
from veriflow.store.experiences import bank_digest


async def blind_fingerprint(store: ExperienceStore, runs: list[RunRecord]) -> str:
    """A rejected candidate has no published fourth arm. Never alias it to Harness."""
    if [r.mode for r in runs] != list(RunMode) or len({r.run_id for r in runs}) != 4:
        raise ValueError("Expected one distinct run per arm")
    config = runs[0].config_json
    ids = config.get("task_ids")
    if (
        not isinstance(ids, list)
        or not ids
        or any(not isinstance(t, str) or not t for t in ids)
        or len(set(ids)) != len(ids)
        or not re.fullmatch("[0-9a-f]{64}", str(config.get("policy_sha256")))
        or config.get("sealed") is not True
        or config.get("max_steps") != 4
        or config.get("reuse_retrieval")
        or config.get("rsi_stage")
    ):
        raise ValueError("Invalid read-only arm policy")
    version = runs[-1].rsi_version
    if not re.fullmatch(r"v[1-9]\d*", version):
        raise ValueError("Published version required")
    for run, tag in zip(runs, ("v0", "v0", "naive-v1", version), strict=True):
        if (
            run.dataset_split != DatasetSplit.HELD_OUT
            or run.rsi_version != tag
            or run.model_name != runs[0].model_name
            or run.config_json != config
        ):
            raise ValueError("Arm configuration drift")
    banks = {}
    for tag in ("naive-v1", version):
        rules = await store.list_experiences(version_tag=tag)
        if not rules or any(
            r.source_task_id in ids or not r.active or r.version_tag != tag for r in rules
        ):
            raise ValueError("Absent or contaminated bank")
        banks[tag] = bank_digest(rules)
        await store.verify_bank(tag, banks[tag])
    if config.get("banks") != banks:
        raise ValueError("Bank version changed")
    declaration = [(r.run_id, r.mode, r.model_name, r.rsi_version, r.config_json) for r in runs]
    return hashlib.sha256(
        json.dumps(declaration, sort_keys=True, allow_nan=False).encode()
    ).hexdigest()
