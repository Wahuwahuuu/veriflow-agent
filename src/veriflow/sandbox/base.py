"""Shared test packaging utilities for sandbox execution."""

from __future__ import annotations

TEST_HARNESS_FOOTER = """

if __name__ == "__main__":
    import sys
    import unittest

    suite = unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__])
    if suite.countTestCases() == 0:
        sys.stderr.write("AssertionError: No unittest.TestCase tests discovered in test script\\n")
        sys.exit(2)
    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
"""


def build_combined_script(code: str, test_code: str) -> str:
    """Combine candidate implementation and unittest script into one runnable module."""
    cleaned_test = test_code.strip()
    if "unittest.main(" in cleaned_test:
        return f"{code.rstrip()}\n\n{cleaned_test}\n"
    return f"{code.rstrip()}\n\n{cleaned_test}\n{TEST_HARNESS_FOOTER}"
