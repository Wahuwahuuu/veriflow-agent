"""Benchmark datasets: built-in offline smoke tasks & BigCodeBench-Hard loader.

Milestone M1 executes `verify_canonical_zero_noise` inside `DockerSandboxPool`
to produce the deterministic 50/50 stratified `evolution` / `held_out` manifest.
"""

from __future__ import annotations

import ast
import hashlib
import sys
from collections import defaultdict

from veriflow.protocols import SandboxBackend
from veriflow.schemas import BenchmarkTask, DatasetSplit

# Core scientific/engineering libs installed in Dockerfile.sandbox (+ Python stdlib)
CORE_SANDBOX_LIBS: frozenset[str] = frozenset(
    {
        "numpy",
        "pandas",
        "scipy",
        "matplotlib",
        "sklearn",
        "scikit-learn",
        "requests",
        "bs4",
        "beautifulsoup4",
        "PIL",
        "pillow",
        "sympy",
        "networkx",
    }
)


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


def _parse_libs(raw_libs: object) -> list[str]:
    if isinstance(raw_libs, list):
        return [str(x) for x in raw_libs]
    if isinstance(raw_libs, str):
        try:
            parsed = ast.literal_eval(raw_libs)
            if isinstance(parsed, list):
                return [str(x) for x in parsed]
        except (SyntaxError, ValueError):
            return [s.strip() for s in raw_libs.split(",") if s.strip()]
    return []


def is_core_lib_compatible(libs: list[str]) -> bool:
    stdlib = sys.stdlib_module_names
    for lib in libs:
        top = lib.split(".")[0]
        if top not in stdlib and top not in CORE_SANDBOX_LIBS:
            return False
    return True


def load_bigcodebench_hard(*, core_libs_only: bool = True) -> list[BenchmarkTask]:
    """Load `bigcode/bigcodebench-hard` from HuggingFace datasets (requires `[eval]` extra)."""
    try:
        from datasets import load_dataset
    except ImportError as exc:
        raise RuntimeError(
            "HuggingFace `datasets` not installed. Run `uv sync --extra eval` to load BigCodeBench-Hard."
        ) from exc

    ds = load_dataset("bigcode/bigcodebench-hard", split="v0.1.2")
    tasks: list[BenchmarkTask] = []
    for row in ds:
        libs = _parse_libs(row.get("libs", []))
        if core_libs_only and not is_core_lib_compatible(libs):
            continue
        tasks.append(
            BenchmarkTask(
                task_id=str(row["task_id"]),
                instruct_prompt=str(row["instruct_prompt"]),
                hidden_test=str(row["test"]),
                libs=libs,
                canonical_solution=str(row.get("canonical_solution", "")),
                entry_point=str(row.get("entry_point", "task_func")),
            )
        )
    return tasks


async def filter_zero_noise_tasks(
    tasks: list[BenchmarkTask], sandbox: SandboxBackend
) -> tuple[list[BenchmarkTask], list[str]]:
    """Gate 1: Execute every task's canonical_solution + hidden_test inside sandbox.

    Only 100% green tasks survive, eliminating false-negative environment noise.
    """
    passed_tasks: list[BenchmarkTask] = []
    dropped_ids: list[str] = []
    for task in tasks:
        res = await sandbox.execute(task.canonical_solution, task.hidden_test)
        if res.passed:
            passed_tasks.append(task)
        else:
            dropped_ids.append(task.task_id)
    return passed_tasks, dropped_ids


def split_evolution_heldout(
    tasks: list[BenchmarkTask], *, seed: str = "veriflow-2026"
) -> tuple[list[BenchmarkTask], list[BenchmarkTask]]:
    """Deterministic 50/50 stratified split by primary library to guarantee zero test leakage."""
    buckets: dict[str, list[BenchmarkTask]] = defaultdict(list)
    for t in tasks:
        primary_lib = sorted(t.libs)[0] if t.libs else "stdlib"
        buckets[primary_lib].append(t)

    evolution: list[BenchmarkTask] = []
    held_out: list[BenchmarkTask] = []
    for lib_key in sorted(buckets):
        group = sorted(
            buckets[lib_key],
            key=lambda x: hashlib.sha256(f"{seed}:{x.task_id}".encode()).hexdigest(),
        )
        for idx, task in enumerate(group):
            if idx % 2 == 0:
                evolution.append(task.model_copy(update={"split": DatasetSplit.EVOLUTION}))
            else:
                held_out.append(task.model_copy(update={"split": DatasetSplit.HELD_OUT}))
    return evolution, held_out
