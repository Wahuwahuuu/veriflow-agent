"""Tests for LocalSubprocessSandbox isolation, timeout killing, and secret hygiene."""

from __future__ import annotations

import os

import pytest

from veriflow.observability.logging import redact_text, register_redacted_secrets
from veriflow.sandbox.local import LocalSubprocessSandbox
from veriflow.schemas import FailureCategory


@pytest.mark.asyncio
async def test_sandbox_scrubs_api_keys_from_child_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "dummy-openai-key-for-env-scrub-test")
    monkeypatch.setenv("DASHSCOPE_API_KEY", "dummy-dashscope-key-for-env-scrub-test")

    sb = LocalSubprocessSandbox(default_timeout_sec=5)
    code = "import os\ndef task_func():\n    return os.environ.get('OPENAI_API_KEY'), os.environ.get('DASHSCOPE_API_KEY')\n"
    test = (
        "import unittest\n"
        "class T(unittest.TestCase):\n"
        "    def test_no_secrets(self):\n"
        "        self.assertEqual(task_func(), (None, None))\n"
    )
    res = await sb.execute(code, test)
    assert res.passed, res.stderr
    assert os.environ.get("OPENAI_API_KEY") == "dummy-openai-key-for-env-scrub-test"


@pytest.mark.asyncio
async def test_sandbox_kills_infinite_loop_on_timeout() -> None:
    sb = LocalSubprocessSandbox(default_timeout_sec=1)
    code = "import time\ndef task_func():\n    while True:\n        time.sleep(0.2)\n"
    test = (
        "import unittest\n"
        "class T(unittest.TestCase):\n"
        "    def test_hang(self):\n"
        "        task_func()\n"
    )
    res = await sb.execute(code, test, timeout_sec=1)
    assert not res.passed
    assert res.timed_out is True
    assert res.error_category == FailureCategory.TIMEOUT


def test_log_redactor_masks_registered_secrets() -> None:
    register_redacted_secrets(["super_secret_token_999"])
    assert redact_text("Auth failed for super_secret_token_999!") == "Auth failed for [REDACTED]!"
