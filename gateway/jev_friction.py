"""Profile-scoped Python boundary for the Go friction retrospective detector.

Detection, evidence assembly, draft assembly and the final verdict contract
live in ``internal/jevnotices`` (ops ``detect_friction``,
``summarize_tool_activity``, ``draft_friction_papercut``). This module only
collects records, pipes them over stdin, and shape-checks what comes back;
it fails closed without an LLM fallback: any malformed or unsafe result
becomes ``friction: false`` with a sanitized error class, so a degraded
bridge can never mint a papercut.
"""

from __future__ import annotations

import json
import logging
import math
import subprocess
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

_DETECT_TIMEOUT = 40
_PURE_OP_TIMEOUT = 10


def _bridge_failure(error: str) -> Dict[str, Any]:
    return {
        "friction": False,
        "category": "",
        "severity": "",
        "confidence": 0.0,
        "error": error,
    }


def _run_bridge(request: Dict[str, Any], *, timeout: int) -> Tuple[Any, Optional[str]]:
    """Pipe one op through the Go binary.

    Returns ``(decoded_stdout, None)`` on success, else ``(None,
    failure_class)``. Never raises: a bridge failure is a diagnostic, and a
    diagnostic must never take the turn pipeline down with it.
    """
    try:
        from gateway.jev_notice import go_formatter_binary

        binary = go_formatter_binary()
        if binary is None:
            return None, "bridge_unavailable"
        completed = subprocess.run(
            [binary],
            input=json.dumps(request, ensure_ascii=False),
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if completed.returncode != 0:
            logger.debug("jevnotice op %s exited %s", request.get("op"), completed.returncode)
            return None, "bridge_exit"
        return json.loads(completed.stdout), None
    except Exception as exc:
        logger.debug("jevnotice op %s failed: %s", request.get("op"), type(exc).__name__)
        return None, "bridge_error"


def _shape_ok(result: Any) -> bool:
    """Minimal shape check on a bridge verdict.

    The Go binary is the single owner of the final verdict contract
    (category/severity sets, confidence range, error-token shape and the
    error/friction consistency rules — ``SanitizeFrictionResult``); this
    boundary only verifies the five fields exist with the right types before
    use.
    """
    if not isinstance(result, dict):
        return False
    confidence = result.get("confidence")
    return (
        type(result.get("friction")) is bool
        and isinstance(result.get("category"), str)
        and isinstance(result.get("severity"), str)
        and isinstance(result.get("error", ""), str)
        and not isinstance(confidence, bool)
        and isinstance(confidence, (int, float))
        and math.isfinite(confidence)
    )


def detect_friction(
    message_text: str,
    final_response: str,
    *,
    tool_activity: str = "",
) -> Dict[str, Any]:
    """Detect tool/workflow friction in one completed turn via the Go binary; never raises."""
    try:
        from hermes_cli.goal_intent import _litellm_credential

        credential = _litellm_credential()
    except Exception as exc:
        logger.debug("friction detector credential failed: %s", type(exc).__name__)
        return _bridge_failure("bridge_error")
    decoded, failure = _run_bridge(
        {
            "op": "detect_friction",
            "message": str(message_text or ""),
            "final_response": str(final_response or ""),
            "tool_activity": str(tool_activity or ""),
            # The scoped key crosses only over stdin, never argv or logs.
            "credential": credential,
        },
        timeout=_DETECT_TIMEOUT,
    )
    if failure is not None:
        return _bridge_failure(failure)
    if not _shape_ok(decoded):
        logger.debug("friction detector returned an invalid result")
        return _bridge_failure("invalid_bridge_result")
    return {
        "friction": decoded["friction"],
        "category": decoded["category"],
        "severity": decoded["severity"],
        "confidence": float(decoded["confidence"]),
        "error": decoded.get("error", ""),
    }


def summarize_tool_activity(
    tool_names: List[str], tool_result_heads: List[str]
) -> str:
    """The compact evidence string for the classifier, assembled in Go.

    Returns "" on any bridge failure — missing evidence never blocks the
    detection call; the classifier runs without it.
    """
    decoded, failure = _run_bridge(
        {
            "op": "summarize_tool_activity",
            "tool_names": tool_names,
            "tool_result_heads": tool_result_heads,
        },
        timeout=_PURE_OP_TIMEOUT,
    )
    if failure is not None or not isinstance(decoded, dict):
        return ""
    activity = decoded.get("tool_activity")
    return activity if isinstance(activity, str) else ""


def draft_friction_papercut(
    *,
    message: str,
    final_response: str,
    tool_activity: str,
    category: str,
    severity: str,
    confidence: float,
    platform: str,
) -> Optional[Dict[str, str]]:
    """The assembled papercut fields for one detected candidate, built in Go.

    Returns None on any bridge failure or malformed draft — the caller skips
    the papercut then; a half-built draft must never reach the journal.
    """
    decoded, failure = _run_bridge(
        {
            "op": "draft_friction_papercut",
            "message": str(message or ""),
            "final_response": str(final_response or ""),
            "tool_activity": str(tool_activity or ""),
            "category": str(category or ""),
            "severity": str(severity or ""),
            "confidence": float(confidence or 0.0),
            "platform": str(platform or ""),
        },
        timeout=_PURE_OP_TIMEOUT,
    )
    if failure is not None or not isinstance(decoded, dict):
        return None
    draft = {key: decoded.get(key) for key in ("summary", "observed", "suggested_fix")}
    if any(not isinstance(value, str) for value in draft.values()):
        return None
    return draft
