"""Profile-scoped Python boundary for the Go friction retrospective detector.

Detection and verdict shape live in ``internal/jevnotices`` (op
``detect_friction``). This module only transports one completed turn over
stdin, validates the structured result, and fails closed without an LLM
fallback: any malformed or unsafe result becomes ``friction: false`` with a
sanitized error class, so a degraded bridge can never mint a papercut.
"""

from __future__ import annotations

import json
import logging
import math
import re
import subprocess
from typing import Any, Dict

logger = logging.getLogger(__name__)

# Mirror plugins/papercuts._ALLOWED_CATEGORIES / _ALLOWED_SEVERITIES. The
# plugin re-validates on log; this boundary rejects anything else earlier so
# the gateway never transports a verdict the store would refuse.
_CATEGORIES = {"tool", "docs", "workflow", "platform", "missing_capability", "repo"}
_SEVERITIES = {"minor", "major"}
_ERROR_TOKEN = re.compile(r"[A-Za-z0-9_.\-]{1,48}")


def _bridge_failure(error: str) -> Dict[str, Any]:
    return {
        "friction": False,
        "category": "",
        "severity": "",
        "confidence": 0.0,
        "error": error,
    }


def _valid_result(result: Any) -> Dict[str, Any] | None:
    """Sanitize one bridge result; ``None`` means reject (the caller fails closed)."""
    if not isinstance(result, dict):
        return None
    friction = result.get("friction")
    category = result.get("category")
    severity = result.get("severity")
    confidence = result.get("confidence")
    error = result.get("error", "")
    if type(friction) is not bool:
        return None
    if not isinstance(category, str) or category not in _CATEGORIES | {""}:
        return None
    if not isinstance(severity, str) or severity not in _SEVERITIES | {""}:
        return None
    if (
        isinstance(confidence, bool)
        or not isinstance(confidence, (int, float))
        or not math.isfinite(confidence)
        or not 0 <= confidence <= 1
    ):
        return None
    if not isinstance(error, str):
        return None
    if error and _ERROR_TOKEN.fullmatch(error) is None:
        return None
    if error and (friction or category or severity):
        return None
    if friction and (category not in _CATEGORIES or severity not in _SEVERITIES):
        return None
    if not error and not friction and (category or severity):
        return None
    return {
        "friction": friction,
        "category": category,
        "severity": severity,
        "confidence": float(confidence),
        "error": error,
    }


def detect_friction(
    message_text: str,
    final_response: str,
    *,
    tool_activity: str = "",
) -> Dict[str, Any]:
    """Detect tool/workflow friction in one completed turn via the Go binary; never raises."""
    try:
        from gateway.jev_notice import go_formatter_binary
        from hermes_cli.goal_intent import _litellm_credential

        binary = go_formatter_binary()
        if binary is None:
            return _bridge_failure("bridge_unavailable")
        request = {
            "op": "detect_friction",
            "message": str(message_text or ""),
            "final_response": str(final_response or ""),
            "tool_activity": str(tool_activity or ""),
            # The scoped key crosses only over stdin, never argv or logs.
            "credential": _litellm_credential(),
        }
        completed = subprocess.run(
            [binary],
            input=json.dumps(request, ensure_ascii=False),
            capture_output=True,
            text=True,
            timeout=40,
        )
        if completed.returncode != 0:
            logger.debug("friction detector exited %s", completed.returncode)
            return _bridge_failure("bridge_exit")
        decoded = json.loads(completed.stdout)
    except Exception as exc:
        logger.debug("friction detector bridge failed: %s", type(exc).__name__)
        return _bridge_failure("bridge_error")
    result = _valid_result(decoded)
    if result is None:
        logger.debug("friction detector returned an invalid result")
        return _bridge_failure("invalid_bridge_result")
    return result
