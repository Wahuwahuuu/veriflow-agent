"""Tests for multi-layer Harness circuit breakers."""

from veriflow.harness.circuit_breaker import HarnessCircuitBreaker


def test_repeated_error_signature_trips_breaker() -> None:
    cb = HarnessCircuitBreaker(repeat_error_limit=2)
    d1 = cb.check_step_progress("KeyError:abc123", "def f(): return 1")
    assert not d1.tripped
    d2 = cb.check_step_progress("KeyError:abc123", "def f(): return 2")
    assert d2.tripped
    assert "repeated_error_signature" in d2.reason


def test_noop_diff_trips_breaker() -> None:
    cb = HarnessCircuitBreaker()
    assert not cb.check_step_progress("ValueError:1", "def f(): return 1").tripped
    d2 = cb.check_step_progress("ValueError:2", "def f(): return 1\n")
    assert d2.tripped
    assert d2.reason == "noop_code_diff_detected"


def test_budget_guards_trip() -> None:
    cb = HarnessCircuitBreaker(max_tokens=1000, max_cost_usd=0.05)
    assert not cb.check_budget(500, 0.01).tripped
    assert cb.check_budget(1001, 0.01).tripped
    assert cb.check_budget(500, 0.06).tripped
