"""Let the next gateway finish a delegation whose run outlived the gateway that dispatched it.

A coding lane or a background Claude run can run in a system service of its own. The run then survives a
gateway restart, but the thread that waits for it does not. So the delegation's ledger row names the run,
and once the row's owner is gone the gateway that now serves the profile takes the row over. It waits for
the run inside the code that would have waited in the first gateway: parsing, resuming, review, receipt and
delivery are those of a run nothing interrupted.
"""

from __future__ import annotations

import json
import logging
import os
import time
from functools import partial
from typing import Any, Dict, List, Set, Tuple

from gateway.status import get_process_start_time
from hermes_state_common import _sql_json_extract
from tools import async_delegation as _ad

logger = logging.getLogger(__name__)

_COLUMNS = (
    "delegation_id", "state", "origin_session", "origin_ui_session_id", "origin_session_id", "parent_session_id",
    "dispatched_at", "completed_at", "delivery_claimed_at", "owner_pid", "owner_started_at", "task_json", "event_json")


def record_detached_run(delegation_id: str, **run: Any) -> bool:
    """Name *run* on the delegation's row as the one a later gateway has to wait for.

    False when no gateway would: there is no such running row, or this process is not a gateway."""
    from tools.process_registry import process_registry

    if not delegation_id or not process_registry._is_gateway:
        return False
    try:
        recorded = _ad._update_delivery(
            "UPDATE async_delegations SET task_json=json_set(task_json, '$.detached_run', json(?)), updated_at=? "
            "WHERE delegation_id=? AND state='running'", (json.dumps(run), time.time(), delegation_id))
    except Exception:
        logger.warning("Async delegation %s: a gateway that replaces this one will not know its run",
                       delegation_id, exc_info=True)
        return False
    with _ad._records_lock:
        if recorded and delegation_id in _ad._records:
            _ad._records[delegation_id]["_outlives_gateway"] = run["unit"]
    return recorded


def units_left_running() -> Set[str]:
    """The units of the runs that the gateway after this one takes over."""
    with _ad._records_lock:
        return {record["_outlives_gateway"] for record in _ad._records.values()
                if record.get("_outlives_gateway") and record.get("status") in _ad._ACTIVE_STATES}


def abandoned_runs() -> List[Dict[str, Any]]:
    """Rows of the active profile that name a detached run, still have a result to deliver and lost their owner."""
    if not _ad._db_path().exists():
        return []
    with _ad._DB_LOCK, _ad._transaction() as conn:
        rows = conn.execute(
            f"SELECT {', '.join(_COLUMNS)} FROM async_delegations WHERE delivery_state='pending' "
            f"AND {_sql_json_extract('task_json', '$.detached_run')} IS NOT NULL "
            "AND (state IN ('running','finalizing') OR event_json IS NOT NULL)").fetchall()
    found = [dict(zip(_COLUMNS, row)) for row in rows]
    return [row for row in found if not _ad._owner_alive(row["owner_pid"], row["owner_started_at"])]


def settle_abandoned_runs(rows: List[Dict[str, Any]]) -> None:
    """Get the result of each of *rows* delivered by this gateway, unless another one is faster."""
    for row in rows:
        try:
            if row["state"] in ("running", "finalizing"):
                _take_over(row)
            else:
                _requeue(row)
        except Exception:
            logger.warning("Async delegation %s: could not settle its abandoned run", row["delegation_id"], exc_info=True)


def _requeue(row: Dict[str, Any]) -> None:
    """Deliver a result its gateway recorded and then did not live to deliver."""
    from tools.process_registry import process_registry

    now, queue = time.time(), process_registry.completion_queue
    if now - (row["completed_at"] or row["dispatched_at"]) > _ad._MAX_COMPLETION_REPLAY_AGE_S:
        return  # the next process start drops it
    if row["delivery_claimed_at"] and now - row["delivery_claimed_at"] < _ad._DELIVERY_CLAIM_SECONDS:
        return
    if any(event.get("delegation_id") == row["delegation_id"] for event in list(queue.queue)):
        return
    queue.put({**json.loads(row["event_json"]), "restored": True})


def _take_over(row: Dict[str, Any]) -> None:
    """Become the owner of an unfinished delegation and wait for its run on a normal delegation worker."""
    from tools.claude_agent_tool import resume_claude_background
    from tools.delegate_lane_tool import resume_lane
    from tools.delegate_tool import _get_max_async_children

    delegation_id, task = row["delegation_id"], json.loads(row["task_json"])
    dead = (row["owner_pid"], row["owner_started_at"])
    own = (os.getpid(), get_process_start_time(os.getpid()))
    if not _change_owner(delegation_id, dead, own):
        return
    evidence: Dict[str, Any] = {"delegation_id": delegation_id}
    resume = resume_claude_background if task.get("result_kind") == _ad.RESULT_KIND_CLI_AGENT else resume_lane
    dispatch = _ad._dispatch(
        delegation_id=delegation_id, goal=task["goal"], goals=None, context=task.get("context"), toolsets=None,
        role=task.get("role") or "", model=task.get("model"), session_key=row["origin_session"],
        parent_session_id=row["parent_session_id"], origin_ui_session_id=row["origin_ui_session_id"] or "",
        origin_session_id=row["origin_session_id"] or "", tool=task.get("tool") or "",
        result_kind=task.get("result_kind") or "", interrupt_fn=None, progress_fn=None, startup_evidence=evidence,
        runner=partial(resume, task["detached_run"], task["goal"], evidence),
        max_async_children=_get_max_async_children(), capacity_error=str,
        adopted={"dispatched_at": row["dispatched_at"], "_outlives_gateway": task["detached_run"]["unit"],
                 **{key: task[key] for key in ("goal_id", *_ad._ROUTING_KEYS) if key in task}})
    if dispatch["status"] == "dispatched":
        logger.info("Took over async delegation %s; waiting for its run %s", delegation_id, task["detached_run"]["unit"])
    else:
        # Left with the dead owner, the row is found again by the next look at the ledger.
        _change_owner(delegation_id, own, dead)
        logger.warning("Async delegation %s: could not take it over yet: %s", delegation_id, dispatch)


def _change_owner(delegation_id: str, old: Tuple[Any, Any], new: Tuple[Any, Any]) -> bool:
    return _ad._update_delivery(
        "UPDATE async_delegations SET owner_pid=?, owner_started_at=?, state='running', updated_at=? "
        "WHERE delegation_id=? AND state IN ('running','finalizing') AND delivery_state='pending' "
        "AND owner_pid IS ? AND owner_started_at IS ?", (*new, time.time(), delegation_id, *old))
