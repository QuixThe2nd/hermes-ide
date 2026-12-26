"""Restart accounting for async delegations: owned units + completion-delivery holds.

A gateway restart must never interrupt background work THIS process is
still running, and must not strand a finished result between queue and
chat delivery. Two figures feed the restart's active-work counts
(``gateway`` folds them in via ``_active_delegation_count``):

- ``owned_active_count()``: live records whose runner lives in THIS
  process (status running/stalling/finalizing and NOT external).
  External records — ``register_background_delegation`` (a mission
  waiting on a human) and ``register_inline_wait`` records — have no
  runner here and must never block: a restart could otherwise wait
  forever on a person.
- ``completion_delivery_hold_count()``: completions this process
  published onto the completion queue but has not yet settled
  (delivered or terminally dropped). The hold spans the whole delivery
  — queued AND popped mid-delivery by the watcher — so a restart
  cannot stop() in the gap where only the durable row would carry the
  result to the next boot. The hold is BOUNDED by
  ``_COMPLETION_HOLD_MAX_SECONDS``: an undeliverable completion
  (missing adapter, exhausted retries) ages out instead of pinning the
  process forever, and its durable row is left ``pending`` — never
  marked delivered — so the next boot replays it.

Neither figure touches ``active_count()``: capacity and scale-to-zero
keep their existing meaning (every live record, external included).

This sibling shares the facade's registry and lock discipline: holds are
counted against the same ``_records`` state under the same
``_records_lock``, so registering and settling a hold always linearizes
with the record transitions it is counted against. The facade
late-imports these functions at its publish/settle call sites; external
callers (``gateway/run_shutdown.py``) import them from here directly.
"""

import time
from typing import Dict

from tools.async_delegation import _LIVE_STATES, _records, _records_lock

# Bound on the completion-delivery hold. The watcher polls every 2s and
# the durable claim machinery converges an unroutable row to terminal
# ``dropped`` after _MAX_DELIVERY_ATTEMPTS claims (~16s of polls); 300s
# covers slow adapter admissions and reconnect flaps with a wide margin
# while never pinning a restart meaningfully.
_COMPLETION_HOLD_MAX_SECONDS = 300.0
# delegation_id -> _hold_clock() timestamp of the queue publication.
# Guarded by _records_lock.
_completion_holds: Dict[str, float] = {}


def unit_blocks_restart(status: str, external: bool, finalizing_seconds: float = 0.0) -> bool:
    """Whether ONE delegation record may pin a gateway restart: a live state whose runner this
    process owns. External records (a mission waiting on a human, an inline wait) have none.
    A record whose result could not be stored stays ``finalizing``, so that state is bounded."""
    if external or status not in _LIVE_STATES:
        return False
    return status != "finalizing" or completion_hold_live(finalizing_seconds)


def completion_hold_live(age_seconds: float, max_seconds: float = _COMPLETION_HOLD_MAX_SECONDS) -> bool:
    """Whether a completion-delivery hold of this age still pins a restart."""
    return 0.0 <= age_seconds < max_seconds


def owned_active_count() -> int:
    """Live delegation units whose runner this process owns (restart-blocking)."""
    with _records_lock:
        now = _hold_clock()
        return sum(unit_blocks_restart(r.get("status"), bool(r.get("external")), now - r.get("_finalizing_since", now))
                   for r in _records.values())


def _hold_clock() -> float:
    """Monotonic clock for hold ages (tests patch this — never wall time)."""
    return time.monotonic()


def _register_completion_hold(delegation_id: str) -> None:
    if not delegation_id:
        return
    with _records_lock:
        _completion_holds[delegation_id] = _hold_clock()


def _register_completion_hold_if_owned(delegation_id: str) -> None:
    """Hold a rail-published completion only when its runner lived here.

    ``publish_terminal_event`` also serves EXTERNAL records (a mission
    terminalizing from whatever process serves it); those completions
    already survive a restart on their durable row, so they never pin the
    process. A record that is already gone (a re-published parked inline
    result) cannot prove ownership and takes no hold either.
    """
    if not delegation_id:
        return
    with _records_lock:
        record = _records.get(delegation_id)
        if record is None or record.get("external"):
            return
        _completion_holds[delegation_id] = _hold_clock()


def hold_accepted_completion(delegation_id: str) -> bool:
    """Hold a completion an adapter is about to accept; True if nothing held it yet."""
    with _records_lock:
        if delegation_id in _completion_holds:
            return False
        _completion_holds[delegation_id] = _hold_clock()
        return True


def _release_completion_hold(delegation_id: str) -> None:
    with _records_lock:
        _completion_holds.pop(delegation_id, None)


def completion_delivery_hold_count() -> int:
    """Owned completions still inside their (bounded) delivery window.

    Expired holds are forgotten here — the in-memory pin is all that
    lapses; the durable row is deliberately untouched (still ``pending``),
    so the next boot replays the completion instead of losing it.

    ``now`` is sampled UNDER ``_records_lock``: a sample taken before the
    lock can be older than a hold a worker registers in the gap, and the
    resulting negative age would prune that new, unsettled hold.
    """
    with _records_lock:
        now = _hold_clock()
        expired = [
            rid for rid, ts in _completion_holds.items()
            if not completion_hold_live(now - ts)
        ]
        for rid in expired:
            _completion_holds.pop(rid, None)
        return len(_completion_holds)


def _clear_completion_holds() -> None:
    """Drop every hold (test reset only; the records lock orders it with
    registrations and counts exactly like a release does)."""
    with _records_lock:
        _completion_holds.clear()
