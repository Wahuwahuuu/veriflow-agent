"""Regression tests for the public self-test boundary and the two shadowing defenses."""

from __future__ import annotations

import ast

import pytest

from tests.conftest import ScriptedLLMProvider
from veriflow.context.compressor import compress_traceback
from veriflow.context.selftest import check_self_test
from veriflow.harness.engine import HarnessEngine
from veriflow.sandbox.local import LocalSubprocessSandbox
from veriflow.schemas import BenchmarkTask, RunMode, RunRecord, StepPhase, TaskStatus
from veriflow.store.sqlite_store import SQLiteStateStore

PUBLIC = """import unittest
class PublicTests(unittest.TestCase):
    def test_public(self):
        self.assertEqual(target(2), 3)
"""


@pytest.mark.parametrize(
    "definition",
    [
        "@decorator\ndef target(x): return 3",
        "async def target(x): return 3",
        "class target: pass",
    ],
)
def test_strip_only_the_actual_entry_point_and_candidate_imports(definition):
    code = (
        "from candidate import target, other as alias\n"
        "def task_func(): return 7\n"
        + definition
        + "\n"
        + PUBLIC.replace(
            "        self.assert", "        from candidate import target\n        self.assert"
        )
    )
    checked = check_self_test(code, "target")
    assert checked.removed_defs == 1 and checked.removed_imports == 2
    assert "from candidate import" not in checked.code and "decorator" not in checked.code
    assert "def task_func" in checked.code and "target(2)" in checked.code
    assert check_self_test(checked.code, "target").code == checked.code


@pytest.mark.parametrize(
    "suite",
    [
        PUBLIC,
        PUBLIC.replace("unittest.", "").replace("import unittest", "from unittest import TestCase"),
        PUBLIC.replace("import unittest", "import unittest as ut").replace("unittest.", "ut."),
    ],
)
def test_preserve_original_valid_suite_and_source_lines(suite):
    assert check_self_test(suite, "target").code == suite


@pytest.mark.parametrize(
    "suite",
    [
        "class Broken(",
        "def target(x): return 3",
        "from candidate import target",
        "import unittest\nclass T(unittest.TestCase): pass",
        "class T:\n    def test_fake(self): pass",
        "return\n" + PUBLIC,
    ],
)
def test_invalid_suite_rejected(suite):
    assert check_self_test(suite, "target").code == ""


async def test_runtime_alone_restores_candidate_but_keeps_test_fixtures():
    sb = LocalSubprocessSandbox()
    candidate = "from math import sqrt as helper\nvalue = 12\ndef target(x): return x"
    suite = """def target(x): return 3
def helper(x): return x
value = 5
""" + PUBLIC.replace(
        "        self.assertEqual(target",
        "        self.assertEqual(value, 5)\n        self.assertEqual(helper(4), 4)\n        self.assertEqual(target",
    )
    bad = await sb.execute(candidate, suite)
    assert not bad.passed
    assert 'File "tests.py"' in bad.stderr and "self.assertEqual(target(2), 3)" in bad.stderr
    good = await sb.execute(candidate + " + 1", suite)
    assert good.passed


async def test_linecache_and_compressor_keep_the_matching_source_line():
    sb = LocalSubprocessSandbox()
    result = await sb.execute("def target(x):\n    return 42 // (x - 2)", PUBLIC)
    assert not result.passed
    assert 'File "tests.py"' in result.stderr and "self.assertEqual(target(2), 3)" in result.stderr
    assert 'File "candidate.py"' in result.stderr and "return 42 // (x - 2)" in result.stderr
    compact, _ = compress_traceback(result.stderr)
    assert 'File "candidate.py", line 2, in target\n    return 42 // (x - 2)' in compact
    assert "ZeroDivisionError" in compact


@pytest.mark.parametrize("invalid", [False, True])
async def test_engine_repairs_using_only_the_executed_public_suite(local_settings, invalid):
    task = BenchmarkTask(
        task_id="synthetic-shadow",
        entry_point="target",
        instruct_prompt="Implement target(x) returning x plus one.",
        hidden_test=PUBLIC.replace("test_public", "test_private_marker"),
    )
    suite = "from candidate import target\ndef target(x): return 3\n" + ("" if invalid else PUBLIC)
    provider = ScriptedLLMProvider(
        ["def target(x): return x", suite, "def target(x): return x + 1"]
    )
    store = SQLiteStateStore(local_settings.veriflow_sqlite_path)
    await store.init()
    try:
        await store.create_run(RunRecord(run_id="shadow", mode=RunMode.HARNESS, model_name="fake"))
        engine = HarnessEngine(
            settings=local_settings, store=store, llm=provider, sandbox=LocalSubprocessSandbox()
        )
        rec = await engine.execute_task(run_id="shadow", task=task, mode=RunMode.HARNESS)
        steps = await store.list_steps("shadow")
        assert steps[-1].phase == StepPhase.BLIND_VERIFY
        assert "private_marker" not in repr(provider.calls) and "private_marker" not in repr(steps)
        assert provider.calls[1]["model"] == local_settings.openai_model
        assert "def target(x)" not in repr(provider.calls[1])
        if invalid:
            assert rec.status == TaskStatus.FAILED and rec.circuit_reason == "invalid_self_test"
            assert rec.current_step == 0 and len(provider.calls) == 2
            assert len(steps) == 3 and not steps[1].code_snapshot
            return
        assert rec.status == TaskStatus.SUCCEEDED and rec.current_step == 2
        assert len(provider.calls) == 3
        checked = steps[1].code_snapshot
        assert not any(isinstance(n, ast.FunctionDef) for n in ast.parse(checked).body)
        assert "from candidate" not in checked
        repair = provider.calls[-1]["messages"][-1]["content"]
        assert checked in repair and "follow the Task Specification" in repair
        assert "self.assertEqual(target(2), 3)" in steps[2].stderr_compact
        assert not steps[2].passed and steps[4].passed
    finally:
        await store.close()
