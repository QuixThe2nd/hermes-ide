"""Restart accounting for async delegations: owned units + completion-delivery holds.

A restart must not interrupt work this process still runs (``owned_active_count()``), nor strand a
finished result before it reaches its chat (``completion_delivery_hold_count()``). A hold lasts from
publication until the delivery settles, at most ``_COMPLETION_HOLD_MAX_SECONDS``; a result that
outlives it stays ``pending`` on its row for a running gateway to take back (``may_take_back``).
"""

import time
from typing import Any, Dict, Optional

from tools.async_delegation import _LIVE_STATES, _records, _records_lock

# The watcher polls every 2s and drops an unroutable row after _MAX_DELIVERY_ATTEMPTS claims
# (~16s); 300s also covers slow adapters and reconnects.
_COMPLETION_HOLD_MAX_SECONDS = 300.0
# The distance between two offers of a refused result stops growing here.
_RETRY_PAUSE_MAX_SECONDS = 30.0
# delegation_id -> _hold_clock() at publication or acceptance. Guarded by _records_lock.
_completion_holds: Dict[str, float] = {}


def unit_blocks_restart(status: str, external: bool, finalizing_seconds: float = 0.0) -> bool:
    """Whether ONE delegation record may pin a gateway restart: a live state whose runner this process
    owns. A record whose result could not be stored stays ``finalizing``, so that state is bounded."""
    if external or status not in _LIVE_STATES:
        return False
    return status != "finalizing" or completion_hold_live(finalizing_seconds)


def completion_hold_live(age_seconds: float, max_seconds: float = _COMPLETION_HOLD_MAX_SECONDS) -> bool:
    """Whether a completion-delivery hold of this age still pins a restart."""
    return 0.0 <= age_seconds < max_seconds


def retry_pause(refusals: int) -> float:
    """Seconds before a result refused this often is offered again."""
    return min(2.0 ** min(refusals - 1, 10), _RETRY_PAUSE_MAX_SECONDS) if refusals > 0 else 0.0


def may_take_back(returns: int, owner_alive: bool, claim_age: Optional[float], idle_seconds: float) -> bool:
    """Whether a running gateway may queue this pending row: no consumer holds a fresh claim on it, and
    it was handed back or its process is gone. Otherwise a live process still has it queued."""
    if claim_age is not None and claim_age <= 300:
        return False
    return (returns > 0 or not owner_alive) and not completion_hold_live(idle_seconds, retry_pause(returns))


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
    """Queue a finished completion. If its runner lived here, it holds the restart until settled; an
    external record, or one already gone, survives a restart on its durable row. The hold goes
    first: a consumer can settle the delivery while the put is still running."""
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
        fresh = delegation_id not in _completion_holds
        _completion_holds.setdefault(delegation_id, _hold_clock())
    return fresh


def _release_completion_hold(delegation_id: str) -> None:
    with _records_lock:
        _completion_holds.pop(delegation_id, None)


def completion_delivery_hold_count() -> int:
    """Results still inside their bounded delivery window. The clock is read under the lock: an
    earlier sample could predate a hold a worker registers meanwhile, and would drop that hold."""
    with _records_lock:
        now = _hold_clock()
        for rid in [rid for rid, ts in _completion_holds.items() if not completion_hold_live(now - ts)]:
            del _completion_holds[rid]
        return len(_completion_holds)
