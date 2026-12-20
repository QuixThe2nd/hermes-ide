"""The retry-window attributes live on the agent, but agent-likes (test
doubles, delegates, future wrappers) may expose them as bound methods or
non-numeric values. ``agent.retry_utils.retry_window_seconds`` is the single
defensive read every consumer uses: it coerces what it can and reads ``0.0``
(window disabled) — never raises — for what it can't.

Regression for the CI run 50583382359 crash class: ``float()`` on a bound
method raised ``TypeError`` inside the exhausted-429 copy path; the
extended-window schedulers read the same attribute the same way.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from agent import transport_retry
from agent.error_classifier import FailoverReason
from agent.retry_utils import rate_limit_retry_window_seconds, retry_window_seconds


class _CallableAttr:
    """Agent-like exposing the window as a bound method (what a
    ``__getattr__``-stubbing test double produces)."""

    def __init__(self, result):
        self._result = result

    def _rate_limit_retry_window_seconds(self):
        return self._result


def test_missing_attribute_reads_as_disabled():
    assert retry_window_seconds(SimpleNamespace(), "_rate_limit_retry_window_seconds") == 0.0


def test_numeric_values_pass_through():
    agent = SimpleNamespace(_rate_limit_retry_window_seconds=60.0)
    assert rate_limit_retry_window_seconds(agent) == 60.0
    # Numeric strings coerce, matching agent_init's float() of the config value.
    assert rate_limit_retry_window_seconds(SimpleNamespace(_rate_limit_retry_window_seconds="120")) == 120.0


@pytest.mark.parametrize("value", ["soon", None, float("nan"), float("inf")])
def test_non_numeric_values_read_as_disabled(value):
    agent = SimpleNamespace(_rate_limit_retry_window_seconds=value)
    assert rate_limit_retry_window_seconds(agent) == 0.0


def test_callable_attribute_is_invoked():
    assert rate_limit_retry_window_seconds(_CallableAttr(45.0)) == 45.0


@pytest.mark.parametrize("result", [None, "soon", lambda: 1.0])  # a callable result is NOT resolved further
def test_callable_returning_non_numeric_reads_as_disabled(result):
    assert rate_limit_retry_window_seconds(_CallableAttr(result)) == 0.0


def test_callable_that_raises_reads_as_disabled():
    def _boom():
        raise RuntimeError("nope")

    agent = SimpleNamespace(_rate_limit_retry_window_seconds=_boom)
    assert rate_limit_retry_window_seconds(agent) == 0.0


def _rate_limit_classified():
    return SimpleNamespace(status_code=429, reason=FailoverReason.rate_limit, retryable=True)


def test_next_rate_limit_retry_tolerates_non_numeric_window():
    """An unreadable window is a disabled window: the table closes (None, the
    turn fails fast) instead of raising TypeError."""
    agent = _CallableAttr(None)
    wait = transport_retry.next_rate_limit_retry(agent, None, _rate_limit_classified(), Exception("rl"), now=0.0)
    assert wait is None


def test_note_rate_limit_failure_tolerates_non_numeric_window():
    agent = _CallableAttr("soon")
    transport_retry.note_rate_limit_failure(agent, now=1000.0)
    assert getattr(agent, "_rate_limit_retry_deadline", None) is None


def test_note_rate_limit_failure_stamps_from_numeric_window():
    agent = SimpleNamespace(_rate_limit_retry_window_seconds=100.0)
    transport_retry.note_rate_limit_failure(agent, now=1000.0)
    assert agent._rate_limit_retry_deadline == 1100.0


def test_next_transport_retry_tolerates_non_numeric_window():
    classified = SimpleNamespace(reason=FailoverReason.timeout, retryable=True)
    agent = SimpleNamespace(_transport_retry_window_seconds=lambda: None)
    assert transport_retry.next_transport_retry(agent, None, classified, now=0.0) is None
