"""Package Python unittests without inferring success from process exit alone."""

from __future__ import annotations

import uuid


def build_combined_script(code: str, test_code: str, *, marker: str = "") -> str:
    """Load only tests declared by the supplied suite, never candidate test classes."""
    return f"""\
import linecache, sys, types, unittest
from unittest import TestCase

def load(source, filename, module):
    linecache.cache[filename] = (len(source), None, source.splitlines(True), filename)
    exec(compile(source, filename, 'exec'), vars(module))

candidate = sys.modules['candidate'] = types.ModuleType('candidate')
tests = sys.modules['verification'] = types.ModuleType('verification')
try:
    load({code!r}, 'candidate.py', candidate)
    vars(tests).update((k, v) for k, v in vars(candidate).items() if not k.startswith('__'))
    # Snapshot before loading the suite. Its own imports and fixtures must survive.
    owned = {{k: v for k, v in vars(candidate).items()
             if not k.startswith('__') and getattr(v, '__module__', None) == candidate.__name__}}
    load({test_code!r}, 'tests.py', tests)
    vars(tests).update(owned)
except SystemExit:
    sys.exit('AssertionError: execution ended before test discovery')
loader = unittest.TestLoader()
suite = unittest.TestSuite(
    loader.loadTestsFromTestCase(cls) for cls in vars(tests).values()
    if isinstance(cls, type) and issubclass(cls, TestCase) and cls.__module__ == tests.__name__
)
count = suite.countTestCases()
if not count:
    sys.exit('AssertionError: No unittest.TestCase tests discovered')
result = unittest.TextTestRunner(verbosity=1).run(suite)
if not result.wasSuccessful():
    sys.exit(1)
if result.testsRun != count or result.skipped or result.expectedFailures:
    sys.exit('AssertionError: test suite did not pass in full')
sys.stderr.write({marker!r})
"""


def prepare_program(code: str, test_code: str) -> tuple[str, str]:
    marker = f"\nVERIFLOW_DONE_{uuid.uuid4().hex}\n"
    return build_combined_script(code, test_code, marker=marker), marker


def check_completion(exit_code: int, stderr: str, marker: str) -> tuple[int, str]:
    if exit_code == 0 and not stderr.endswith(marker):
        return 1, "AssertionError: test runner exited without a verdict"
    return exit_code, stderr.removesuffix(marker)
