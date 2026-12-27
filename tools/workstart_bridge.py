"""Bridge to the Go workstart decision engine (internal/workstart).

The delegate_* work-start delivery-mode decisions and their user/model-visible
strings are owned by the Go module; this module is the thin runtime bridge:
gather the session facts, invoke the helper, apply the verdict. Resolution
reuses the shared gateway/gobuild.py HelperBinary — a content-hash-cached
binary under HERMES_HOME, built once per source change, never per call.

Absent-helper posture (fresh deployments without a Go toolchain, or a failed
build): the STRICT work-start gate fails CLOSED to inline — a result always
returns within the turn, which is the pre-detach behavior; the WIDE
explicit-argument gate fails OPEN exactly like the context-unavailable
fallback; owned strings degrade to short generic refusals. Nothing here ever
raises.
"""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
from typing import Any, Dict, Optional, Tuple

from gateway.gobuild import HelperBinary

logger = logging.getLogger(__name__)

_HELPER = HelperBinary(
    module="workstart",
    sources=("workstart.go", "bridge.go", "goal_adopt.go", "goal_hold.go", "replay.go", "cmd/workstart/main.go"),
    build_target="./cmd/workstart",
    cache_dir="workstart",
    binary_stem="workstart",
    label="workstart decision helper",
    failure_hint=(
        "work-start delivery decisions fail closed to inline and rejection "
        "strings degrade until a Go toolchain is available"
    ),
)

_HELPER_TIMEOUT_SECONDS = 10

_UNSET = object()

# Degraded strings for the absent-helper posture — deliberately short and
# generic; the owned, actionable phrasing lives in internal/workstart.
_FALLBACK_CAPACITY = (
    "Async delegation capacity reached ({running} running). "
    "Wait for one to finish, then retry."
)
_FALLBACK_REJECTION = (
    "The background dispatch was rejected and NO WORK WAS STARTED. "
    "Wait for a running delegation to finish, then retry."
)
_FALLBACK_MISSION_REJECTION = (
    "The background registration was rejected and the mission was rolled "
    "back — nothing is running. Wait for a running delegation to finish, "
    "then retry."
)
_FALLBACK_ACCEPTANCE_NOTE = (
    "The lane run is underway in the background; its receipt re-enters the "
    "conversation as a new message when it finishes. Do not wait or poll."
)
_FALLBACK_ACCEPTANCE_NOTES = {
    "claude_acceptance_note": (
        "The Claude Code run is underway in the background; its result "
        "re-enters the conversation as a new message when the run finishes. "
        "Do not wait or poll."
    ),
    "mission_acceptance_note": (
        "The assistant mission is underway in the background; the outcome "
        "re-enters the conversation as a new message when the mission "
        "completes or is cancelled. Do not wait or poll."
    ),
}


def helper_reachable() -> bool:
    """True when the binary is pinned/cached or a Go toolchain can build it."""
    return _HELPER.peek() is not None or shutil.which("go") is not None


def session_facts() -> Dict[str, Any]:
    """The CURRENT session's delivery facts, in workstart.Session shape.

    Mirrors the predicates the pre-Go Python code consulted, gathered on the
    caller's thread where the contextvars live. Any failure degrades to
    context-unavailable — the same "answer capable, never wedge" fallback the
    pre-Go code used when gateway.session_context could not be imported.
    """
    try:
        from gateway import session_context as sc
    except Exception:
        return {"context_available": False}
    try:
        facts: Dict[str, Any] = {
            "context_available": True,
            "async_delivery_supported": bool(sc.async_delivery_supported()),
            "single_query_session": sc.get_session_env(
                "HERMES_SINGLE_QUERY_SESSION", ""
            )
            == "1",
        }
        try:
            from tools.async_delegation import _current_origin_session_id

            facts["origin_session_id"] = _current_origin_session_id() or ""
        except Exception:
            facts["origin_session_id"] = ""
        if facts["origin_session_id"]:
            try:
                facts["session_history_delivery_declared"] = bool(
                    sc.session_history_delivery_supported()
                )
            except Exception:
                facts["session_history_delivery_declared"] = False
        return facts
    except Exception:
        return {"context_available": False}


def _invoke(command: str, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Run one helper command; None when unavailable, failed, or garbled."""
    binary = _HELPER.get()
    if binary is None:
        return None
    try:
        proc = subprocess.run(
            [binary, command],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            timeout=_HELPER_TIMEOUT_SECONDS,
        )
    except Exception:
        logger.debug(
            "workstart helper %s invocation failed", command, exc_info=True
        )
        return None
    if proc.returncode != 0:
        logger.debug(
            "workstart helper %s exited %s: %s",
            command,
            proc.returncode,
            proc.stderr.strip(),
        )
        return None
    try:
        out = json.loads(proc.stdout)
    except ValueError:
        logger.debug(
            "workstart helper %s returned non-JSON: %.200r", command, proc.stdout
        )
        return None
    return out if isinstance(out, dict) else None


def goal_adopt(delegations, sessions, now, limit, goal_id=""):
    """Wait deadlines of the ledger rows a goal takes over, and which of its own need no more waiting."""
    plan = _invoke("goal_adopt", dict(goal_id=goal_id, delegations=delegations, sessions=sessions, now=now, limit=limit))
    if plan and isinstance(plan.get("deadlines"), dict):
        return plan["deadlines"], plan.get("settled") or []
    own = [d for d in delegations if d["session_id"] and d["session_id"] in sessions]
    return ({d["delegation_id"]: now + limit for d in own if d["delivery"] == "pending" and not d["goal_id"]},
            [d["delegation_id"] for d in own
             if goal_id and d["goal_id"] == goal_id and d["delivery"] in ("inline", "dropped")])


def goal_hold(live, deadlines, now, limit, *, goal_id, events, handled, adopted=()):
    """Apply workstart's deadline plan, retaining the bounded wait without a helper."""
    plan = _invoke("goal_hold", dict(live=list(live), progress=live, deadlines=deadlines, now=now, limit=limit,
                                     goal_id=goal_id, events=events, handled=handled, adopted=list(adopted)))
    if (plan and isinstance(plan.get("deadlines"), dict) and isinstance(plan.get("until"), (int, float))
            and isinstance(plan.get("ignore"), bool)):
        return plan["deadlines"], plan["until"], plan.get("handled") or [], plan["ignore"]
    seen = dict.fromkeys(handled)
    seen.update((e["delegation_id"], None) for e in events
                if (e.get("goal_id") == goal_id or not e.get("goal_id") and e.get("delegation_id") in adopted)
                and e.get("delegation_id") and not e.get("task_failure_notice"))
    kept = {k: end for k, end in deadlines.items()
            if k != "count-only" and k not in seen and end > now}
    for key, stamp in live.items():
        if key in seen:
            continue
        end = deadlines.get(key, now + limit)
        if end and 0 < stamp <= now:
            end = max(end, stamp + limit)
        kept[key] = end if end > now else 0.0
    return kept, max(kept.values(), default=0.0), list(seen), bool(events) and len(seen) == len(handled)


def decide(
    *, facts: Optional[Dict[str, Any]] = None, explicit: Any = _UNSET
) -> Optional[Dict[str, Any]]:
    """The session's internal default + delivery gate. None = helper absent."""
    payload: Dict[str, Any] = {
        "session": facts if facts is not None else session_facts()
    }
    if explicit is not _UNSET:
        payload["explicit"] = explicit
        payload["has_explicit"] = True
    return _invoke("decide", payload)


def resolve_background(*, explicit: Any = _UNSET) -> Optional[bool]:
    """The internal background default (or explicit coercion). None = absent."""
    verdict = decide(explicit=explicit)
    if verdict is None:
        return None
    return bool(verdict.get("background"))


def delivery_supported() -> Optional[Tuple[bool, str]]:
    """The wide background-delivery gate. None = helper absent."""
    verdict = decide()
    if verdict is None:
        return None
    return (
        bool(verdict.get("delivery_supported")),
        str(verdict.get("unsupported_reason") or ""),
    )


def lane_outcome(
    dispatch_status: str,
    dispatch_error: str,
    *,
    facts: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """The lane's reply shape for a registry dispatch outcome. None = absent."""
    return _invoke(
        "lane_outcome",
        {
            "session": facts if facts is not None else session_facts(),
            "dispatch": {"status": dispatch_status, "error": dispatch_error or ""},
        },
    )


def format_string(kind: str, *, running: int = 0, reason: str = "") -> Optional[str]:
    """One owned user/model-visible string. None = helper absent."""
    out = _invoke("format", {"kind": kind, "running": running, "reason": reason})
    if not out:
        return None
    text = out.get("text")
    return text if isinstance(text, str) and text else None


def capacity_error(running: int) -> str:
    text = format_string("capacity_error", running=running)
    if text:
        return text
    return _FALLBACK_CAPACITY.format(running=running)


def _rejection_fallback(reason: str, *, mission: bool = False) -> str:
    if mission:
        base = _FALLBACK_MISSION_REJECTION
        return base if not reason else f"{base[:-1]} — reason: {reason}."
    base = _FALLBACK_REJECTION
    return base if not reason else f"{base[:-1]} — reason: {reason}."


def lane_rejection_error(reason: str = "") -> str:
    return format_string("lane_rejection", reason=reason) or _rejection_fallback(
        reason
    )


def claude_rejection_error(reason: str = "") -> str:
    return format_string(
        "claude_rejection", reason=reason
    ) or _rejection_fallback(reason)


def mission_rejection_error(reason: str = "") -> str:
    return format_string(
        "mission_rejection", reason=reason
    ) or _rejection_fallback(reason, mission=True)


def lane_acceptance_note() -> str:
    return format_string("acceptance_note") or _FALLBACK_ACCEPTANCE_NOTE


def claude_acceptance_note() -> str:
    return format_string("claude_acceptance_note") or _FALLBACK_ACCEPTANCE_NOTES[
        "claude_acceptance_note"
    ]


def mission_acceptance_note() -> str:
    return format_string("mission_acceptance_note") or _FALLBACK_ACCEPTANCE_NOTES[
        "mission_acceptance_note"
    ]


def batch_capacity_error(running: int) -> str:
    text = format_string("batch_capacity_error", running=running)
    if text:
        return text
    return _FALLBACK_CAPACITY.format(running=running)
