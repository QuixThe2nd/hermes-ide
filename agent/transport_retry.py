"""Time-bounded extended retry budget for transport-class API failures.

2026-11-12 incident: a ~25-minute WAN outage made every turn burn its
``api_max_retries`` (4 attempts, ~8 min) and die, even though the link
recovered intermittently. Transport/transient verdicts (timeout /
server_error / overloaded, retryable) now earn extra attempts inside a
configurable time window (``agent.transport_retry_window_seconds``, default
25 min) with capped exponential backoff + jitter, clamped to the remaining
window. Non-transient verdicts (401/403 auth, 400 format, context-length)
keep the existing fast-fail.

Rate-limit (429) verdicts have their own extended window, measured from the
first 429 of the turn (``agent.rate_limit_retry_window_seconds``, default a
week): a provider-stated reset time (``resets_at`` / Retry-After) is the wait
— never clamped at the regular retry's 600s cap, floored at the 1s base
quantum so a sub-second hint cannot hot-loop the provider — and the doubling
schedule 1→2→4→…→600s applies when the provider stated none; every wait is
clamped to the remaining window. A rate-limited turn waits instead of dying;
``window <= 0`` restores the legacy fast-fail.

The budget bookkeeping lives on the AGENT (``_transport_retry_deadline`` /
``_transport_retry_attempts``), not on ``TurnRetryState`` — a fresh state is
built per API-call iteration, while the window spans the whole user turn.
The turn prolog resets both fields at the top of every user turn.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any, Optional

from agent.error_classifier import FailoverReason
# NOTE: ``jittered_backoff`` is imported lazily inside the schedulers below
# (never at module top): tests/agent/conftest.py zeroes
# ``agent.retry_utils.jittered_backoff`` for the whole test directory, and a
# top-level ``from`` binding snapshots whatever object is in place at first
# import — order-dependent and immune to later patches (and to the
# ``real_retry_backoff`` opt-out). Same contract as
# agent/turn_recovery.py::compute_error_backoff.

logger = logging.getLogger("agent.conversation_loop")

# Infrastructure-shaped failures: the same request can succeed once the link
# or the upstream recovers. Everything else (auth, format, context-length,
# rate limits, billing) keeps its own policy.
_TRANSPORT_RETRY_REASONS = frozenset({
    FailoverReason.timeout,
    FailoverReason.server_error,
    FailoverReason.overloaded,
})

DEFAULT_TRANSPORT_RETRY_WINDOW_SECONDS = 1500.0
_TRANSPORT_RETRY_BASE_DELAY = 5.0
_TRANSPORT_RETRY_MAX_DELAY = 120.0


def is_transport_retry_classified(classified: Any) -> bool:
    """True when a classified error is a transient transport failure the
    extended window may keep retrying."""
    reason = getattr(classified, "reason", None)
    return bool(getattr(classified, "retryable", False)) and reason in _TRANSPORT_RETRY_REASONS


def next_transport_retry(agent: Any, _retry: Any, classified: Any, now: Optional[float] = None) -> Optional[float]:
    """Schedule the next extended attempt: capped exponential backoff + jitter
    clamped to the remaining window.

    Returns the wait in seconds, or ``None`` when the budget is closed (error
    not transport-class, window disabled/``<= 0``, or the window expired).
    The deadline is stamped on the first qualifying call and the attempts
    counter increments on every scheduled wait."""
    if not is_transport_retry_classified(classified):
        return None
    from agent.retry_utils import retry_window_seconds

    window = retry_window_seconds(agent, "_transport_retry_window_seconds")
    if window <= 0:
        return None
    now = time.monotonic() if now is None else now
    deadline = getattr(agent, "_transport_retry_deadline", None)
    if deadline is None:
        deadline = now + window
        agent._transport_retry_deadline = deadline
    remaining = deadline - now
    if remaining <= 0:
        return None

    attempts = getattr(agent, "_transport_retry_attempts", 0) + 1
    agent._transport_retry_attempts = attempts
    from agent.retry_utils import jittered_backoff

    wait = jittered_backoff(
        attempts, base_delay=_TRANSPORT_RETRY_BASE_DELAY, max_delay=_TRANSPORT_RETRY_MAX_DELAY)
    return min(wait, remaining)


# ── Rate-limit extended window ───────────────────────────────────────────
#
# The retry-storm fix: once a turn's regular retries end on a 429, the turn
# keeps waiting instead of dying. Same agent-level bookkeeping shape as the
# transport window above (a fresh TurnRetryState is built per API-call
# iteration, the window spans the whole user turn).

DEFAULT_RATE_LIMIT_RETRY_WINDOW_SECONDS = 604800.0  # one week
# Spec schedule: 1s, 2s, 4s, 8s … doubling (small jitter OK), capped at 600s.
_RATE_LIMIT_RETRY_BASE_DELAY = 1.0
_RATE_LIMIT_RETRY_MAX_DELAY = 600.0


def is_rate_limit_retry_classified(classified: Any) -> bool:
    """True only for a rate-limit (429) verdict. Overloaded stays in the
    transport window; auth and billing/credit verdicts never earn waits."""
    return (
        getattr(classified, "status_code", None) == 429
        and getattr(classified, "reason", None) is FailoverReason.rate_limit
        and bool(getattr(classified, "retryable", False))
    )


def _provider_reset_seconds(api_error: Exception, now: Optional[float] = None) -> Optional[float]:
    """Seconds until the provider's stated reset, or ``None`` when the error
    carries none. ``reset_at`` arrives as epoch s, epoch ms, or ISO-8601
    depending on the provider (``_parse_absolute_timestamp`` covers all
    three — a bare ``float()`` would misread epoch-ms as far-future seconds
    and refuse ISO strings). A reset in the past is absent — never a reason
    to shorten the wait."""
    from agent.agent_runtime_helpers import extract_api_error_context
    from agent.credential_pool import _parse_absolute_timestamp

    reset_at = _parse_absolute_timestamp(extract_api_error_context(api_error).get("reset_at"))
    if reset_at is None:
        return None
    remaining = reset_at - (time.time() if now is None else now)
    return remaining if remaining > 0 else None


def schedule_rate_limit_wait(
    attempt: int,
    reset_after: Optional[float],
    *,
    window: float = DEFAULT_RATE_LIMIT_RETRY_WINDOW_SECONDS,
    remaining: Optional[float] = None,
) -> float:
    """Pure scheduler: the wait for the next extended rate-limit retry.

    Reset-time first: a provider-stated reset/Retry-After IS the wait (the
    regular retry path's 600s Retry-After cap does not apply here), floored
    at the 1s base quantum so a sub-second hint cannot hot-loop the
    provider; without one the schedule doubles 1→2→4→…→600s per attempt.
    Every wait is clamped to the remaining window. ``attempt`` is 1-based.

    Raises ``ValueError("no reset table")`` when the window is disabled
    (``<= 0`` — the legacy fast-fail) and ``ValueError("rate-limit retry
    window spent")`` once the window is exhausted; the caller then ends the
    turn exactly as before (max-retries exhaustion)."""
    if window <= 0:
        raise ValueError("no reset table")
    if remaining is None:
        remaining = window
    if remaining <= 0:
        raise ValueError("rate-limit retry window spent")
    if reset_after is not None:
        wait = max(reset_after, _RATE_LIMIT_RETRY_BASE_DELAY)
    else:
        from agent.retry_utils import jittered_backoff

        wait = jittered_backoff(
            attempt, base_delay=_RATE_LIMIT_RETRY_BASE_DELAY, max_delay=_RATE_LIMIT_RETRY_MAX_DELAY)
    return min(wait, remaining)


def next_rate_limit_retry(agent: Any, _retry: Any, classified: Any, api_error: Exception, now: Optional[float] = None) -> Optional[float]:
    """Schedule the next extended rate-limit attempt for the turn.

    Returns the wait in seconds, or ``None`` when the table is closed (error
    not a 429 verdict, window disabled/``<= 0``, or the window expired —
    terminal). The deadline is stamped defensively (in case the prolog did
    not run) and the attempts counter increments on every scheduled wait."""
    if not is_rate_limit_retry_classified(classified):
        return None
    from agent.retry_utils import rate_limit_retry_window_seconds

    window = rate_limit_retry_window_seconds(agent)
    now = time.monotonic() if now is None else now
    deadline = getattr(agent, "_rate_limit_retry_deadline", None)
    if deadline is None:
        deadline = now + window
        agent._rate_limit_retry_deadline = deadline
    try:
        wait = schedule_rate_limit_wait(
            getattr(agent, "_rate_limit_retry_attempts", 0) + 1,
            _provider_reset_seconds(api_error),
            window=window,
            remaining=deadline - now,
        )
    except ValueError:
        return None
    agent._rate_limit_retry_attempts = getattr(agent, "_rate_limit_retry_attempts", 0) + 1
    return wait


def note_rate_limit_failure(agent: Any, now: Optional[float] = None) -> None:
    """Stamp the window deadline from the FIRST rate-limit failure of the
    turn, so earlier regular-retry time counts against the window. Called
    from the retry prolog, before the extended window is ever consulted."""
    from agent.retry_utils import rate_limit_retry_window_seconds

    window = rate_limit_retry_window_seconds(agent)
    if window <= 0 or getattr(agent, "_rate_limit_retry_deadline", None) is not None:
        return
    now = time.monotonic() if now is None else now
    agent._rate_limit_retry_deadline = now + window


def rate_limit_status_line(reset_hint_text: str, wait: float) -> str:
    """The one visible line per extended wait: "Rate limited. [Resets in
    ~58m.] Retrying in 58m." """
    from agent.usage_pricing import format_duration_compact

    suffix = f" Resets in {reset_hint_text.strip()}." if reset_hint_text and reset_hint_text.strip() else ""
    return f"Rate limited.{suffix} Retrying in {format_duration_compact(wait)}."


def extended_retry_kind(rate_limit_wait: Optional[float], transport_wait: Optional[float]) -> Optional[str]:
    """Which extended table answers: the rate-limit table first (a 429 is the
    more specific verdict and its window is the week-scale one), the
    transport window second, ``None`` when neither is open."""
    if rate_limit_wait is not None:
        return "rate_limit"
    if transport_wait is not None:
        return "transport"
    return None


@dataclass(frozen=True)
class ExtendedRetryOutcome:
    """One scheduled extended wait. ``kind`` is "rate_limit" (the rate-limit
    table answered first) or "transport"; ``interrupted`` carries the abort
    result dict when /stop landed during the wait (``None`` otherwise)."""

    wait: float
    kind: str
    interrupted: Any = None


def run_extended_retry(
    agent: Any,
    api_error: Exception,
    _retry: Any,
    classified: Any = None,
    *,
    messages: Any,
    conversation_history: Any,
    api_call_count: int,
    status: Any = None,
) -> Optional[ExtendedRetryOutcome]:
    """Sleep through the next scheduled extended wait — the rate-limit table
    first, then the transport window — emitting ONE visible status line per
    rate-limit wait through ``status`` (``agent._emit_diagnostic_status``).

    Returns the scheduled outcome, or ``None`` when no table is open (the
    caller ends the turn with the exhausted result). Interrupts and steering
    redirects are handled by the shared interruptible sleep: on /stop the
    outcome carries the abort result; on a redirect the caller rebuilds the
    turn (``_retry.restart_with_redirected_messages``)."""
    if classified is None:
        from agent.error_classifier import classify_api_error

        classified = classify_api_error(
            api_error,
            provider=getattr(agent, "provider", None) or getattr(agent, "_provider", None),
            model=getattr(agent, "model", None) or getattr(agent, "_model", None),
        )

    # The rate-limit table is consulted first; the transport window is only
    # consulted when the rate-limit table is closed (each consult mutates
    # the turn's window bookkeeping — never consult the same table twice).
    rate_limit_wait = next_rate_limit_retry(agent, _retry, classified, api_error)
    transport_wait = None if rate_limit_wait is not None else next_transport_retry(agent, _retry, classified)
    kind = extended_retry_kind(rate_limit_wait, transport_wait)
    if kind is None:
        return None
    wait = rate_limit_wait if kind == "rate_limit" else transport_wait

    if kind == "rate_limit":
        from agent.turn_recovery import reset_hint

        _emit = status or getattr(agent, "_emit_diagnostic_status", None)
        if callable(_emit):
            _emit(rate_limit_status_line(reset_hint(api_error), wait))
    _attempts = getattr(agent, "_rate_limit_retry_attempts" if kind == "rate_limit" else "_transport_retry_attempts", 0)
    from agent.retry_utils import retry_window_seconds

    _window = retry_window_seconds(agent, f"_{kind}_retry_window_seconds")
    _label = "Rate-limit window wait" if kind == "rate_limit" else "Transport-retry window wait"
    logger.info(
        "%s%s: retries exhausted but the window is open — extended attempt %d (waiting %.0fs; window %.0fs)",
        agent.log_prefix, _label, _attempts, wait, _window,
    )

    # Bound via turn_api_error so the existing patch seam (tests patch
    # turn_api_error.interruptible_backoff_sleep) keeps working.
    from agent.turn_api_error import interruptible_backoff_sleep

    interrupted = interruptible_backoff_sleep(
        agent, wait, _retry, messages=messages, conversation_history=conversation_history,
        api_call_count=api_call_count,
        abort_message=f"Interrupt detected during extended {kind} retry wait, aborting.",
        interrupt_text=(
            f"Operation interrupted: extended {kind} retry after error "
            f"({type(api_error).__name__}: {agent._clean_error_message(str(api_error))})."
        ),
        activity_label=f"extended {kind} retry (wait {int(wait)}s)",
    )
    return ExtendedRetryOutcome(wait=wait, kind=kind, interrupted=interrupted)
