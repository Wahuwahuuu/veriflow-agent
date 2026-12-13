"""Pinned source, deterministic quota, score gate and public metadata tests."""

from __future__ import annotations

import hashlib
import io
import json
from collections import Counter
from unittest.mock import AsyncMock

import pytest
from scripts import build_dataset_manifest as builder

from veriflow.eval import dataset
from veriflow.schemas import BenchmarkTask, DatasetSplit, FailureCategory, SandboxResult


def task(i: int) -> BenchmarkTask:
    lib = ["stdlib", "pandas", "numpy", "bs4", "sklearn"][i % 5]
    return BenchmarkTask(
        task_id=f"BigCodeBench/{i}",
        libs=["io"] if lib == "stdlib" else ["io", lib],
        instruct_prompt="prompt_canary",
        canonical_solution="program_canary",
        hidden_test="suite_canary",
    )


def test_pinned_source_rejects_wrong_bytes_before_parsing(monkeypatch):
    urls = []
    monkeypatch.setenv("HF_ENDPOINT", "https://example.invalid")

    def download(url, timeout):
        urls.append(url)
        return io.BytesIO(b"changed")

    monkeypatch.setattr(dataset, "urlopen", download)
    with pytest.raises(ValueError, match="SHA-256"):
        dataset._download_parquet()
    assert dataset.REVISION in urls[0] and dataset.SPLIT in urls[0]
    monkeypatch.setenv("HF_ENDPOINT", "http://example.invalid")
    with pytest.raises(ValueError, match="HTTPS"):
        dataset._download_parquet()
    assert len(urls) == 1


def test_complete_prompt_keeps_indentation_and_alias_normalization():
    row = {
        "task_id": "BigCodeBench/13",
        "libs": "['Pillow', 'PIL.Image', 'beautifulsoup4', 'scikit-learn', 'io']",
        "complete_prompt": "import io\ndef task_func():",
        "canonical_solution": "    return 2\n",
        "instruct_prompt": "Do not prepend this",
        "test": "fake_suite",
        "entry_point": "task_func",
    }
    parsed = dataset._from_row(row)
    assert parsed.canonical_solution == "import io\ndef task_func():\n    return 2\n"
    assert parsed.libs == ["PIL", "bs4", "io", "sklearn"]
    assert dataset.primary_library(parsed) == "PIL"
    assert dataset.is_core_lib_compatible(["imp", "asyncore", "smtpd", "numpy.linalg", "Pillow"])
    assert not dataset.is_core_lib_compatible(["_pydatetime", "_sha2"])
    assert not dataset.is_core_lib_compatible(["pandas", "unlisted"])
    with pytest.raises(ValueError):
        dataset._parse_libs("[1, 'foo']")
    with pytest.raises(ValueError):
        dataset._from_row({**row, "test": ""})


@pytest.mark.parametrize("n", [0, 1, 2, 5, 59, 60, 61, 85, 148])
def test_global_balance_disjoint_per_stratum_stable_order(n):
    tasks = [task(i) for i in range(n)]
    left, right = dataset.split_evolution_heldout(tasks)
    assert (left, right) == dataset.split_evolution_heldout(tasks[::-1])
    assert len(left) == len(right) == n // 2
    assert len({t.task_id for t in left + right}) == 2 * (n // 2)
    assert all(t.split == DatasetSplit.EVOLUTION for t in left)
    assert all(t.split == DatasetSplit.HELD_OUT for t in right)
    assert all(t.split == DatasetSplit.SMOKE for t in tasks)
    a, b = Counter(map(dataset.primary_library, left)), Counter(map(dataset.primary_library, right))
    assert all(abs(a[k] - b[k]) <= 1 for k in a.keys() | b.keys())
    with pytest.raises(ValueError, match="Duplicate"):
        dataset.split_evolution_heldout([task(0), task(0)])


@pytest.mark.parametrize("n", [60, 61, 84, 101])
async def test_public_artifact_exact_threshold_no_cap_and_reserve(tmp_path, n):
    tasks = [task(i) for i in range(n)]
    sandbox = AsyncMock()
    sandbox.execute.return_value = SandboxResult(exit_code=0, passed=True, stderr="stderr_canary")
    manifest = await builder.verify_manifest(tasks, sandbox, concurrency=4)
    assert sandbox.execute.await_count == n
    sandbox.execute.assert_awaited_with("program_canary", "suite_canary")
    assert len(manifest["reserve"]) == n % 2
    assert len(manifest["held_out"]) == len(manifest["evolution"]) == n // 2
    rows = manifest["evolution"] + manifest["held_out"] + manifest["reserve"]
    assert {r["task_id"] for r in rows} == {t.task_id for t in tasks}
    assert all(set(row) == {"task_id", "libs", "primary_lib"} for row in rows)
    path = tmp_path / "manifest.json"
    digest = builder.publish(manifest, path)
    reversed_manifest = await builder.verify_manifest(tasks[::-1], sandbox, concurrency=1)
    assert builder.publish(reversed_manifest, path) == digest
    assert hashlib.sha256(path.read_bytes()).hexdigest() == digest
    assert json.loads(path.read_text()) == manifest
    assert "canary" not in path.read_text()


@pytest.mark.parametrize(
    ("n", "failure"), [(59, FailureCategory.IMPORT), (82, FailureCategory.SANDBOX_ERROR)]
)
async def test_insufficient_count_or_infra_failure_aborts_before_publish(
    n, failure, tmp_path, monkeypatch
):
    tasks = [task(i) for i in range(n + 2)]
    tasks[-1].libs = ["unsupported"]
    sandbox = AsyncMock()
    sandbox.execute.side_effect = [SandboxResult(exit_code=0, passed=True)] * n + [
        SandboxResult(exit_code=1, passed=False, error_category=failure, stderr="private_canary")
    ]
    monkeypatch.setattr(builder, "DockerSandboxPool", lambda _: sandbox)
    monkeypatch.setattr(builder, "load_bigcodebench_hard", lambda **kw: tasks)
    path = tmp_path / "previous.json"
    path.write_text("preserve")
    monkeypatch.setattr(builder, "OUTPUT", path)
    with pytest.raises(builder.GateError) as info:
        await builder.build()
    sandbox.stop.assert_awaited_once()
    assert path.read_text() == "preserve"
    assert info.value.funnel == {
        "loaded": n + 2,
        "unsupported": 1,
        "eligible": n + 1,
        "failed": 1,
        "failure_categories": {failure: 1},
        "N_verified": n,
        "minimum": 60,
    }
