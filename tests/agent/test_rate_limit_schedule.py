"""Deterministic pin of the extended rate-limit retry schedule.

The e2e tests (tests/agent/test_transport_retry_window_e2e.py) drive the live
loop with real sleeps plus jitter, so they can only assert envelopes. This
file pins the exact contract of
``agent.transport_retry.schedule_rate_limit_wait`` under a fake clock:

- no provider reset hint → the schedule doubles 1s, 2s, 4s, 8s, … capped at
  the 600s per-attempt ceiling;
- the total window is 604800s (7 days): the last wait is clamped to the
  remaining window, and once the window is spent the scheduler raises
  ``ValueError("rate-limit retry window spent")``;
- a provider reset hint IS the wait, unclamped by the 600s schedule cap;
- a disabled window (``<= 0``) raises ``ValueError("no reset table")``.

Determinism comes from replacing ``agent.retry_utils.jittered_backoff`` with
its jitter-free core (``jitter_ratio=0``): ``schedule_rate_limit_wait``
imports it lazily from that module, so the patch lands regardless of the
tests/agent autouse stub in conftest.py. No real clock, no real sleeps —
the simulated wall clock advances by exactly each scheduled wait, mirroring
how the turn loop derives ``remaining`` from the first-failure deadline.
"""

from __future__ import annotations

import pytest

from agent import retry_utils
from agent.transport_retry import (
    DEFAULT_RATE_LIMIT_RETRY_WINDOW_SECONDS,
    schedule_rate_limit_wait,
)

SEVEN_DAYS_SECONDS = 7 * 24 * 60 * 60


@pytest.fixture(autouse=True)
def _deterministic_backoff(monkeypatch):
    """Jitter-free doubling core: the jitter draw is the only nondeterminism
    in the schedule, and the Go twin pins this same core as JitteredBase."""
    def no_jitter(attempt, *, base_delay, max_delay, **_ignored):
        return min(base_delay * (2 ** (attempt - 1)), max_delay)

    monkeypatch.setattr(retry_utils, "jittered_backoff", no_jitter)


def _walk_window(window):
    """Drive the scheduler the way the turn loop does: a fake clock starts at
    the first rate-limit failure, advances by exactly each scheduled wait,
    and ``remaining`` is what's left of the window. Returns (waits, error)."""
    now = 0.0
    attempt = 1
    waits = []
    while True:
        remaining = window - now
        try:
            wait = schedule_rate_limit_wait(
                attempt, None, window=window, remaining=remaining)
        except ValueError as exc:
            return waits, exc
        waits.append(wait)
        now += wait
        attempt += 1


def test_default_window_is_seven_days():
    assert DEFAULT_RATE_LIMIT_RETRY_WINDOW_SECONDS == SEVEN_DAYS_SECONDS == 604800.0


def test_no_reset_hint_doubles_to_per_attempt_cap():
    expected = [1, 2, 4, 8, 16, 32, 64, 128, 256, 512, 600, 600, 600]
    got = [
        schedule_rate_limit_wait(attempt, None, remaining=604800.0)
        for attempt in range(1, len(expected) + 1)
    ]
    assert got == expected


def test_seven_day_window_clamps_last_wait_then_refuses():
    waits, err = _walk_window(604800.0)

    # The walk opens with the exact doubling schedule.
    assert waits[:11] == [1, 2, 4, 8, 16, 32, 64, 128, 256, 512, 600]
    # …then sits at the 600s per-attempt cap until the window runs out. The
    # walk length is exact: the prefix sums to 1623s, then 1005 waits at the
    # cap spend 603000s, leaving a final wait clamped to the 177s remaining —
    # 1017 waits in all, spending the whole 7-day window to the second.
    assert len(waits) == 1017
    assert all(wait == 600.0 for wait in waits[11:-1])
    assert waits[-1] == 177.0
    assert sum(waits) == 604800.0
    # Once nothing remains, the scheduler refuses and the turn fails fast.
    assert str(err) == "rate-limit retry window spent"

def test_reset_hint_is_the_wait_unclamped_by_schedule_cap():
    # A hint beyond the 600s schedule cap is honoured verbatim…
    assert schedule_rate_limit_wait(12, 3600.0, remaining=604800.0) == 3600.0
    # …a short hint shortens the wait below what the schedule would say…
    assert schedule_rate_limit_wait(8, 45.0, remaining=604800.0) == 45.0
    # …a sub-second hint floors at the 1s base quantum (no hot-looping)…
    assert schedule_rate_limit_wait(1, 0.2, remaining=604800.0) == 1.0
    # …and a hint still clamps to the remaining window.
    assert schedule_rate_limit_wait(1, 3600.0, remaining=100.0) == 100.0


def test_disabled_window_raises_no_reset_table():
    for window in (0.0, -1.0):
        with pytest.raises(ValueError, match="no reset table"):
            schedule_rate_limit_wait(1, None, window=window)
        # A reset hint does not reopen a disabled window either.
        with pytest.raises(ValueError, match="no reset table"):
            schedule_rate_limit_wait(1, 3600.0, window=window)


def test_spent_window_raises_even_with_reset_hint():
    with pytest.raises(ValueError, match="rate-limit retry window spent"):
        schedule_rate_limit_wait(1, 3600.0, window=604800.0, remaining=0.0)
