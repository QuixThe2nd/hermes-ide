"""Restart accounting for async delegations: owned units + completion-delivery holds.

A restart must not interrupt work only this process can finish (``owned_active_count()``), nor strand a
finished result before it reaches its chat (``completion_delivery_hold_count()``). A run the next gateway
takes over (``async_delegation_handover``) is not such work. A result holds a
restart for at most ``_COMPLETION_HOLD_MAX_SECONDS`` counted from its publication, or from its first
acceptance if it was restored; returning and re-accepting it resumes that clock and never restarts
it. One that outlives it stays ``pending`` on its row for a running gateway (``may_take_back``).
"""

import time
from typing import Any, Dict, Optional, Tuple

from tools.async_delegation import _LIVE_STATES, _records, _records_lock

# The watcher polls every 2s and drops an unroutable row after _MAX_DELIVERY_ATTEMPTS claims
# (~16s); 300s also covers slow adapters and reconnects.
_COMPLETION_HOLD_MAX_SECONDS = 300.0
# The distance between two offers of a refused result stops growing here.
_RETRY_PAUSE_MAX_SECONDS = 30.0
# delegation_id -> (_hold_clock() when its window opened, whether this process still owes the delivery).
# An entry outlives its hold until the result is settled here, so a later acceptance finds the clock.
# Guarded by _records_lock.
_completion_holds: Dict[str, Tuple[float, bool]] = {}


def unit_blocks_restart(status: str, external: bool, finalizing_seconds: float = 0.0,
                        outlives_gateway: bool = False) -> bool:
    """Whether ONE delegation record may pin a gateway restart: a live state whose runner this process
    owns. A run that outlives the gateway has no time limit and is finished by the next one, so only
    its end needs this process. A record whose result could not be stored stays ``finalizing``, so that
    state is bounded."""
    if external or status not in _LIVE_STATES:
        return False
    if status == "finalizing":
        return completion_hold_live(finalizing_seconds)
    return not outlives_gateway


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
    """Live delegation units that only this process can finish (restart-blocking)."""
    with _records_lock:
        now = _hold_clock()
        return sum(unit_blocks_restart(r.get("status"), bool(r.get("external")), now - r.get("_finalizing_since", now),
                                       bool(r.get("_outlives_gateway"))) for r in _records.values())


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
            _completion_holds[delegation_id] = (_hold_clock(), True)
    try:
        process_registry.completion_queue.put(evt)
    except BaseException:
        _release_completion_hold(delegation_id)
        raise


def hold_accepted_completion(delegation_id: str) -> bool:
    """Hold a completion an adapter is about to accept; True if nothing held it yet."""
    with _records_lock:
        since, owed = _completion_holds.get(delegation_id, (_hold_clock(), False))
        _completion_holds[delegation_id] = (since, True)
    return not owed


def pause_completion_hold(delegation_id: str) -> None:
    """Stop holding for a result that was handed back, but keep its clock for the next acceptance."""
    with _records_lock:
        if delegation_id in _completion_holds:
            _completion_holds[delegation_id] = (_completion_holds[delegation_id][0], False)


def _release_completion_hold(delegation_id: str) -> None:
    with _records_lock:
        _completion_holds.pop(delegation_id, None)


def completion_delivery_hold_count() -> int:
    """Results still inside their bounded delivery window. The clock is read under the lock: an
    earlier sample could predate a hold a worker registers meanwhile, and would miss that hold."""
    with _records_lock:
        now = _hold_clock()
        return sum(owed and completion_hold_live(now - since) for since, owed in _completion_holds.values())
