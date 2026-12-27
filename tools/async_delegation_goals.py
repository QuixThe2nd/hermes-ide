"""Hand a goal the outstanding delegations its conversation dispatched without one."""

from __future__ import annotations

import json
from typing import Dict, List, Tuple

from tools import async_delegation as ad
from tools.workstart_bridge import goal_adopt


def adopt_for_goal(session_ids: List[str], goal_id: str, now: float, limit: float) -> Tuple[Dict[str, float], List[str]]:
    """Tag the adopted units with ``goal_id`` and return their wait deadlines by delegation id, plus
    the units of this goal that no completion event will report any more.

    The ledger is the source: unlike the in-memory records it survives a restart, belongs to one
    home, and stays pending until a turn has really received the result.
    """
    marks = ",".join("?" * len(session_ids))
    with ad._DB_LOCK, ad._transaction() as conn:
        # A result delivered as an event is left out: the turn receiving it settles the wait.
        rows = conn.execute(
            f"""SELECT delegation_id, parent_session_id,
                       CASE delivery_state WHEN 'delivered' THEN 'inline' ELSE delivery_state END, task_json
                FROM async_delegations WHERE parent_session_id IN ({marks})
                 AND (delivery_state!='delivered' OR delivery_claim LIKE 'inline%')""", session_ids).fetchall()
    if not rows:
        return {}, []
    units = [
        {"delegation_id": unit, "session_id": session, "delivery": delivery or "",
         "goal_id": json.loads(task or "{}").get("goal_id") or ""}
        for unit, session, delivery, task in rows
    ]
    deadlines, settled = goal_adopt(units, session_ids, now, limit, goal_id)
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
    return adopted, settled
