"""Pinned BigCodeBench-Hard references, deterministic splits and offline smoke tasks."""

from __future__ import annotations

import ast
import asyncio
import hashlib
import io
import os
import re
import sys
from collections import Counter, defaultdict
from urllib.parse import urlsplit
from urllib.request import urlopen

from veriflow.eval.blind_verify import BlindScore, blind_verify
from veriflow.protocols import SandboxBackend
from veriflow.schemas import BenchmarkTask, DatasetSplit, FailureCategory

DATASET = "bigcode/bigcodebench-hard"
SPLIT = "v0.1.2"
REVISION = "298d2cc7b96612e15e47313c3603ee124cee0c1f"
PARQUET_SHA256 = "4249a9c44eeac49d7fca73aa97c5ecf1f3561b99596399646b376bc127e3a34e"
SEED = "veriflow-2026"

CORE_SANDBOX_LIBS = frozenset(
    {
        "numpy",
        "pandas",
        "scipy",
        "matplotlib",
        "sklearn",
        "requests",
        "bs4",
        "PIL",
        "sympy",
        "networkx",
    }
)
_ALIASES = {
    "scikit-learn": "sklearn",
    "scikit_learn": "sklearn",
    "beautifulsoup4": "bs4",
    "pillow": "PIL",
    "pil": "PIL",
}

# Supported host interpreters are 3.11 and 3.12. Match the 3.11 sandbox on either host.
STDLIB_311 = (sys.stdlib_module_names - {"_pydatetime", "_pylong", "_sha2"}) | {
    "_bootsubprocess",
    "_sha256",
    "_sha512",
    "asynchat",
    "asyncore",
    "distutils",
    "imp",
    "smtpd",
}


def get_builtin_smoke_tasks() -> list[BenchmarkTask]:
    """Deterministic stdlib tasks for instant zero-network smoke runs and CI verification."""
    return [
        BenchmarkTask(
            task_id="smoke/merge_intervals",
            split=DatasetSplit.SMOKE,
            libs=["typing"],
            instruct_prompt=(
                "Write a Python function `task_func(intervals: list[tuple[int, int]]) -> list[tuple[int, int]]` "
                "that merges all overlapping or adjacent closed integer intervals (e.g., `(1, 3)` and `(3, 5)` merge to `(1, 5)`). "
                "Handle empty input, unsorted intervals, and negative bounds without mutating the caller's list."
            ),
            canonical_solution=(
                "def task_func(intervals):\n"
                "    if not intervals:\n"
                "        return []\n"
                "    ordered = sorted((min(a, b), max(a, b)) for a, b in intervals)\n"
                "    merged = [ordered[0]]\n"
                "    for start, end in ordered[1:]:\n"
                "        last_s, last_e = merged[-1]\n"
                "        if start <= last_e:\n"
                "            merged[-1] = (last_s, max(last_e, end))\n"
                "        else:\n"
                "            merged.append((start, end))\n"
                "    return merged\n"
            ),
            hidden_test=(
                "import unittest\n"
                "class TestMergeIntervals(unittest.TestCase):\n"
                "    def test_empty(self):\n"
                "        self.assertEqual(task_func([]), [])\n"
                "    def test_unsorted_and_touching(self):\n"
                "        src = [(5, 8), (1, 3), (3, 5), (-4, -1)]\n"
                "        copy = list(src)\n"
                "        self.assertEqual(task_func(src), [(-4, -1), (1, 8)])\n"
                "        self.assertEqual(src, copy)\n"
                "    def test_nested(self):\n"
                "        self.assertEqual(task_func([(1, 10), (2, 3), (4, 8)]), [(1, 10)])\n"
            ),
        ),
        BenchmarkTask(
            task_id="smoke/csv_aggregate",
            split=DatasetSplit.SMOKE,
            libs=["csv", "io"],
            instruct_prompt=(
                "Write a Python function `task_func(csv_text: str) -> dict[str, float]` that parses a CSV string "
                "with columns `category,amount`. Ignore blank rows or rows where `amount` cannot be parsed as a finite float "
                "(reject NaN and inf). Strip whitespace around category names and return totals rounded to 2 decimal places."
            ),
            canonical_solution=(
                "import csv, io, math\n"
                "def task_func(csv_text: str) -> dict[str, float]:\n"
                "    totals = {}\n"
                "    reader = csv.DictReader(io.StringIO(csv_text.strip()))\n"
                "    for row in reader:\n"
                "        cat = (row.get('category') or '').strip()\n"
                "        raw = (row.get('amount') or '').strip()\n"
                "        if not cat or not raw:\n"
                "            continue\n"
                "        try:\n"
                "            val = float(raw)\n"
                "        except ValueError:\n"
                "            continue\n"
                "        if not math.isfinite(val):\n"
                "            continue\n"
                "        totals[cat] = totals.get(cat, 0.0) + val\n"
                "    return {k: round(v, 2) for k, v in totals.items()}\n"
            ),
            hidden_test=(
                "import unittest\n"
                "class TestCsvAggregate(unittest.TestCase):\n"
                "    def test_dirty_rows(self):\n"
                "        text = 'category,amount\\n food , 10.15\\nfood,2.05\\ntech,NaN\\ntech,inf\\nbad,abc\\n , 5\\ntech,3.333\\n'\n"
                "        self.assertEqual(task_func(text), {'food': 12.2, 'tech': 3.33})\n"
            ),
        ),
        BenchmarkTask(
            task_id="smoke/json_flatten",
            split=DatasetSplit.SMOKE,
            libs=["typing"],
            instruct_prompt=(
                "Write a Python function `task_func(obj: dict, sep: str = '.') -> dict[str, object]` "
                "that recursively flattens nested dictionaries into dotted keys. Non-dict values (including lists) "
                "must be kept as leaf values; an empty nested dict `{}` should map to `{}` at its key."
            ),
            canonical_solution=(
                "def task_func(obj: dict, sep: str = '.') -> dict:\n"
                "    out = {}\n"
                "    def _walk(prefix, node):\n"
                "        if isinstance(node, dict) and node:\n"
                "            for k, v in node.items():\n"
                "                key = f'{prefix}{sep}{k}' if prefix else str(k)\n"
                "                _walk(key, v)\n"
                "        elif prefix:\n"
                "            out[prefix] = node\n"
                "    _walk('', obj)\n"
                "    return out\n"
            ),
            hidden_test=(
                "import unittest\n"
                "class TestJsonFlatten(unittest.TestCase):\n"
                "    def test_nested_and_empty(self):\n"
                "        data = {'a': {'b': 1, 'c': [2, 3]}, 'd': {}, 'e': None}\n"
                "        self.assertEqual(task_func(data), {'a.b': 1, 'a.c': [2, 3], 'd': {}, 'e': None})\n"
                "    def test_empty_root(self):\n"
                "        self.assertEqual(task_func({}), {})\n"
            ),
        ),
    ]


def _normalize(lib: str) -> str:
    top = lib.strip().partition(".")[0]
    return _ALIASES.get(top.lower(), top)


def _parse_libs(raw: object) -> list[str]:
    if isinstance(raw, str):
        raw = ast.literal_eval(raw) if raw.strip().startswith("[") else raw.split(",")
    if not isinstance(raw, list) or not all(isinstance(x, str) and x.strip() for x in raw):
        raise ValueError("Invalid dependency metadata")
    return sorted({_normalize(lib) for lib in raw})


def is_core_lib_compatible(libs: list[str]) -> bool:
    return all(_normalize(lib) in STDLIB_311 | CORE_SANDBOX_LIBS for lib in libs)


def primary_library(task: BenchmarkTask) -> str:
    return min({_normalize(lib) for lib in task.libs} - STDLIB_311, default="stdlib")


def _download_parquet() -> bytes:
    # Bypass dataset code, implicit HF auth and disk caches. Authenticate the bytes
    # before parsing, including when a temporary HF_ENDPOINT is supplied.
    base = os.environ.get("HF_ENDPOINT", "https://huggingface.co").rstrip("/")
    url = urlsplit(base)
    if (
        url.scheme != "https"
        or not url.hostname
        or url.username is not None
        or url.query
        or url.fragment
    ):
        raise ValueError("HF_ENDPOINT must be an HTTPS origin without credentials")
    path = f"datasets/{DATASET}/resolve/{REVISION}/data/{SPLIT}-00000-of-00001.parquet"
    with urlopen(f"{base}/{path}", timeout=60) as response:
        data = response.read(551903 + 1)
    if hashlib.sha256(data).hexdigest() != PARQUET_SHA256:
        raise ValueError("Dataset SHA-256 mismatch")
    return data


def _from_row(row: dict[str, str]) -> BenchmarkTask:
    if not re.fullmatch(r"BigCodeBench/[0-9]+", row["task_id"]):
        raise ValueError("Invalid BigCodeBench task ID")
    if not all(row[k].strip() for k in ("complete_prompt", "canonical_solution", "test")):
        raise ValueError("Incomplete reference row")
    return BenchmarkTask(
        task_id=row["task_id"],
        libs=_parse_libs(row["libs"]),
        instruct_prompt=row["instruct_prompt"],
        hidden_test=row["test"],
        canonical_solution=row["complete_prompt"] + "\n" + row["canonical_solution"],
        entry_point=row["entry_point"],
    )


def load_bigcodebench_hard(*, core_libs_only: bool = True) -> list[BenchmarkTask]:
    try:
        import pyarrow.parquet as pq
    except ImportError:
        raise RuntimeError("Run make sync-eval before loading BigCodeBench-Hard") from None

    table = pq.read_table(
        io.BytesIO(_download_parquet()),
        use_threads=False,
        columns=[
            "task_id",
            "libs",
            "instruct_prompt",
            "test",
            "complete_prompt",
            "canonical_solution",
            "entry_point",
        ],
    )
    tasks = [_from_row(row) for row in table.to_pylist()]
    if len(tasks) != 148 or len({t.task_id for t in tasks}) != len(tasks):
        raise ValueError("Unexpected task count or duplicate IDs in pinned split")
    return [t for t in tasks if not core_libs_only or is_core_lib_compatible(t.libs)]


async def filter_zero_noise_tasks(
    tasks: list[BenchmarkTask],
    sandbox: SandboxBackend,
    *,
    concurrency: int = 1,
    failures: Counter[FailureCategory] | None = None,
) -> tuple[list[BenchmarkTask], list[str]]:
    """Only the blind boundary receives a suite. Bound work before the lease timer starts."""
    if concurrency < 1:
        raise ValueError("concurrency must be positive")
    slots = asyncio.Semaphore(concurrency)

    async def verify(task: BenchmarkTask) -> BlindScore:
        async with slots:
            return await blind_verify(task, task.canonical_solution, sandbox)

    scores = await asyncio.gather(*(verify(t) for t in tasks))
    passed, dropped = [], []
    for task, score in zip(tasks, scores, strict=True):
        if score.passed and score.exit_code == 0 and score.error_category == FailureCategory.NONE:
            passed.append(task)
        else:
            dropped.append(task.task_id)
            if failures is not None:
                failures[score.error_category] += 1
    return passed, dropped


def split_evolution_heldout(
    tasks: list[BenchmarkTask], *, seed: str = SEED
) -> tuple[list[BenchmarkTask], list[BenchmarkTask]]:
    """Pair within strata, then pair the odd tails globally. At most one remains."""
    if len({t.task_id for t in tasks}) != len(tasks):
        raise ValueError("Duplicate task IDs")

    def rank(task: BenchmarkTask) -> bytes:
        return hashlib.sha256(f"{seed}:{task.task_id}".encode()).digest()

    buckets: dict[str, list[BenchmarkTask]] = defaultdict(list)
    for task in tasks:
        buckets[primary_library(task)].append(task)

    evolution, held_out, tails = [], [], []
    for key in sorted(buckets):
        group = sorted(buckets[key], key=rank)
        if len(group) % 2:
            tails.append(group.pop())
        evolution.extend(group[::2])
        held_out.extend(group[1::2])
    tails.sort(key=rank)
    if len(tails) % 2:
        tails.pop()  # Highest-ranked tail is the deterministic reserve.
    evolution.extend(tails[::2])
    held_out.extend(tails[1::2])
    return (
        [t.model_copy(update={"split": DatasetSplit.EVOLUTION}) for t in evolution],
        [t.model_copy(update={"split": DatasetSplit.HELD_OUT}) for t in held_out],
    )
