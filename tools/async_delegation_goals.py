"""Hand a starting goal the outstanding delegations its conversation dispatched before it."""

from __future__ import annotations

import json
from typing import Dict, List

from tools import async_delegation as ad
from tools.workstart_bridge import goal_adopt


def adopt_for_goal(session_ids: List[str], goal_id: str, now: float, limit: float) -> Dict[str, float]:
    """Tag the adopted units with ``goal_id`` and return their wait deadlines by delegation id.

    The ledger is the source: unlike the in-memory records it survives a restart, belongs to one
    home, and stays pending until a turn has really received the result.
    """
    marks = ",".join("?" * len(session_ids))
    with ad._DB_LOCK, ad._transaction() as conn:
        rows = conn.execute(
            f"""SELECT delegation_id, parent_session_id, delivery_state, task_json
                FROM async_delegations WHERE parent_session_id IN ({marks})""", session_ids).fetchall()
    if not rows:
        return {}
    units = [
        {"delegation_id": unit, "session_id": session, "delivery": delivery or "",
         "goal_id": json.loads(task or "{}").get("goal_id") or ""}
        for unit, session, delivery, task in rows
    ]
    deadlines = goal_adopt(units, session_ids, now, limit)
    adopted = {}
    with ad._DB_LOCK, ad._transaction() as conn:
        for unit, deadline in deadlines.items():
            # Both payloads: recovery rebuilds a lost event from the task and replays a finished
            # one as stored. Since the read above the result may have been delivered, or another
            # goal may have taken the row.
            if conn.execute(
                """UPDATE async_delegations SET task_json=json_set(COALESCE(task_json, '{}'), '$.goal_id', ?),
                          event_json=json_set(event_json, '$.goal_id', ?)
                   WHERE delegation_id=? AND delivery_state='pending'
                     AND COALESCE(json_extract(task_json, '$.goal_id'), '')=''""", (goal_id, goal_id, unit)).rowcount:
                adopted[unit] = deadline
    with ad._records_lock:
        for unit in adopted:
            if record := ad._records.get(unit):
                record["goal_id"] = goal_id
    return adopted
