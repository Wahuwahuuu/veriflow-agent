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


def test_three_failures_and_noop_priority():
    cb = HarnessCircuitBreaker()
    first, second, third = (cb.check_step_progress("A", "code") for _ in range(3))
    assert not first.tripped and not first.diagnostic_hint
    assert not second.tripped and second.diagnostic_hint
    assert third.tripped and third.reason == "repeated_error_signature:A"


def test_empty_or_distinct_failure_breaks_streak_including_history():
    for separator in ("", "B"):
        cb = HarnessCircuitBreaker()
        cb.seed_from_history(["A", separator], last_code="v2")
        fresh = cb.check_step_progress("A", "v3")
        assert not fresh.tripped and not fresh.diagnostic_hint
        assert cb.check_step_progress("A", "v4").diagnostic_hint
        assert cb.check_step_progress("A", "v5").tripped


def test_budget_inclusive_at_exact_boundary():
    cb = HarnessCircuitBreaker(max_tokens=1000, max_cost_usd=0.05)
    assert cb.check_budget(1000, 0).tripped
    assert cb.check_budget(999, 0.05).tripped
