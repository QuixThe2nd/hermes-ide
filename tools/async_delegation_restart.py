"""Restart accounting for async delegations: owned units + completion-delivery holds.

A gateway restart must not interrupt background work this process is still running, nor strand a
finished result between the queue and its chat. ``owned_active_count()`` counts the first and
``completion_delivery_hold_count()`` the second: a hold lasts from publication until the delivery
settles, but at most ``_COMPLETION_HOLD_MAX_SECONDS``. A result that outlives its hold stays
``pending`` on its row and is replayed by the next start.

``active_count()`` keeps its meaning (every live record, external included).
"""

import time
from typing import Any, Dict

from tools.async_delegation import _LIVE_STATES, _records, _records_lock

# The watcher polls every 2s and drops an unroutable row after _MAX_DELIVERY_ATTEMPTS claims
# (~16s); 300s also covers slow adapters and reconnects.
_COMPLETION_HOLD_MAX_SECONDS = 300.0
# delegation_id -> _hold_clock() at publication or acceptance. Guarded by _records_lock.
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


def enqueue_held(evt: Dict[str, Any]) -> None:
    """Queue a finished completion, holding the restart until it is settled if its runner lived here.

    An external record, or one already gone, survives a restart on its durable row and takes no hold.
    The hold goes first: a consumer can settle the delivery while the put is still running. A failed
    put leaves only the pending row."""
    from tools.process_registry import process_registry
    delegation_id = str(evt.get("delegation_id") or "")
    with _records_lock:
        if not _records.get(delegation_id, {"external": True}).get("external"):
            _completion_holds[delegation_id] = _hold_clock()
    try:
        process_registry.completion_queue.put(evt)
    except BaseException:
        _release_completion_hold(delegation_id)
        raise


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
    """Owned completions still inside their bounded delivery window. Expired holds are forgotten;
    their rows stay pending. The clock is read under the lock: an earlier sample could be older
    than a hold a worker registers meanwhile, and its negative age would drop that new hold."""
    with _records_lock:
        now = _hold_clock()
        expired = [
            rid for rid, ts in _completion_holds.items()
            if not completion_hold_live(now - ts)
        ]
        for rid in expired:
            _completion_holds.pop(rid, None)
        return len(_completion_holds)
