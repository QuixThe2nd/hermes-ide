"""Automatic goals: the check after each turn and the one forced turn it may grant.

The questions, the request and the decision live in Go (``internal/jevnotices/goal_delivery.go``).
This module collects what the human typed and applies the decision to the stored goal. Explicit
``/goal`` goals never come here; ``GoalManager.evaluate_after_turn`` keeps judging those.
"""

from __future__ import annotations

import logging
from typing import Any, Callable, Dict, List, Optional

from hermes_cli.goals import GoalManager, _decision, _get_session_db, gather_background_processes

logger = logging.getLogger(__name__)

_CHECK_TIMEOUT = 30  # two 8 s attempts in Go, plus process start and slack


def _typed_text(row: Dict[str, Any]) -> str:
    """The human's part of one stored user row; envelopes and notices are left to Go."""
    from agent.context_compressor import user_originated_turn_view
    from agent.message_content import flatten_message_text
    from agent.skill_commands import _SKILL_INVOCATION_PREFIX, describe_skill_invocation

    view = user_originated_turn_view(row)
    if view is None or row["display_metadata"].get("from_bot"):
        return ""
    text = flatten_message_text(view.get("content"))
    # A /skill turn is stored expanded, possibly behind an envelope; restore what was typed.
    head, prefix, body = text.partition(_SKILL_INVOCATION_PREFIX)
    if prefix and (not head.strip() or head.rstrip().endswith("]")):
        return head + (describe_skill_invocation(prefix + body, separator=" ") or "")
    return text


def recent_user_messages(session_id: str) -> List[str]:
    """Recent user messages, oldest first, without bots, summaries and compaction copies."""
    from hermes_state_timeline import recent_user_rows

    db = _get_session_db()
    rows = recent_user_rows(db, session_id) if db is not None else []
    return [text for _, text in dict.fromkeys((row["timestamp"], _typed_text(row)) for row in rows) if text]


def _ask(mgr: GoalManager, last_response: str, gate_failed: bool) -> Dict[str, Any]:
    """Go's decision for this turn. Every failure is a ``stop`` that carries an error class."""
    from gateway.jev_friction import _run_bridge
    from hermes_cli.goal_intent import _litellm_credential

    try:
        result, error = _run_bridge({
            "op": "evaluate_goal_delivery", "user_messages": recent_user_messages(mgr.session_id),
            "goal": mgr.state.goal, "final_response": last_response, "forced_turns": mgr.state.forced_turns,
            # The scoped key crosses only over stdin, never argv or logs.
            "gate_failed": gate_failed, "credential": _litellm_credential(),
        }, timeout=_CHECK_TIMEOUT)
    except Exception as exc:
        logger.debug("goal delivery check could not start: %s", type(exc).__name__)
        result, error = None, "bridge_error"
    if error is None and not (isinstance(result, dict) and result.get("decision") in _APPLY):
        error = "invalid_bridge_result"
    return result if error is None else {"decision": "stop", "error": error}


def _done(mgr: GoalManager, reason: str, _error: Optional[str]) -> Dict[str, Any]:
    mgr.mark_done(reason)
    return _decision("done", False, None, "done", reason, "✓ Goal achieved")


def _continue(mgr: GoalManager, reason: str, _error: Optional[str]) -> Dict[str, Any]:
    mgr.state.forced_turns += 1
    mgr._save()
    return _decision("active", True, mgr.next_continuation_prompt(), "continue", reason, "↻ Continuing toward goal")


def _wait(mgr: GoalManager, reason: str, _error: Optional[str]) -> Dict[str, Any]:
    mgr._save()  # no barrier: the job's result starts the turn that is checked next
    return _decision("active", False, None, "wait", reason, "")


def _pause(mgr: GoalManager, reason: str, _error: Optional[str]) -> Dict[str, Any]:
    return mgr._pause_decision("waiting for your reply", "pause", reason, "")


def _stop(mgr: GoalManager, reason: str, error: Optional[str]) -> Dict[str, Any]:
    why = f"delivery check unavailable ({error})" if error else "automatic follow-up already used"
    return mgr._pause_decision(why, "stop", reason, "")


_APPLY: Dict[str, Callable[[GoalManager, str, Optional[str]], Dict[str, Any]]] = {
    "done": _done, "continue": _continue, "wait": _wait, "pause": _pause, "stop": _stop,
}


def loop_reply_beside_job(mgr: GoalManager) -> bool:
    """True when a /loop tick just ran while the goal waits for a job that will still report. The turn
    of that report is checked: the tick's reply is not about the goal and must not use up its forced turn."""
    from hermes_cli.loops import load_loop

    loop = load_loop(mgr.session_id) if mgr.state.last_verdict == "wait" else None
    return loop is not None and loop.awaiting_response and any(
        job.get("notify_on_complete") for job in gather_background_processes(owner_task_id=mgr.session_id))


def evaluate_delivery(
    mgr: GoalManager, last_response: str, gate_decision: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Check one finished turn of an automatic goal and apply the decision.

    A failing quality gate proves the goal unfinished, so nothing is asked, but the turn it forces
    comes out of the same allowance.
    """
    if gate_decision is not None and not gate_decision["should_continue"]:
        return gate_decision  # out of retries and already paused
    result = _ask(mgr, last_response, gate_failed=gate_decision is not None)
    error = result.get("error")
    if error:
        logger.warning("goal delivery check failed: %s", error)
    changed = mgr._adopt_stored(mgr.state)  # the user may have changed the goal meanwhile
    if changed is not None:
        return changed
    if error or gate_decision is not None:
        reason = error or gate_decision["reason"]
    else:
        reason = ", ".join(f"{name} {result.get(name)}" for name in ("finished", "wait_user", "wait_bg"))
    mgr.state.last_verdict, mgr.state.last_reason = result["decision"], reason
    applied = _APPLY[result["decision"]](mgr, reason, error)
    return gate_decision if gate_decision is not None and applied["should_continue"] else applied
