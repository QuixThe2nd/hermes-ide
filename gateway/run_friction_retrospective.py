"""Post-turn friction retrospective: Jev detects tool/workflow friction and,
when not in dry-run, logs it through the papercuts plugin.

Opt-in (``papercuts.retrospective.enabled``, default false) and dry-run by
default (``papercuts.retrospective.dry_run``, default true): a dry-run
candidate is an agent.log line only — nothing reaches the papercuts journal
until the profile owner turns dry_run off. Both gates are read from the
profile owning the source, per turn.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any, Tuple

if TYPE_CHECKING:
    from gateway.run import GatewayRunner

logger = logging.getLogger("gateway.run")

_EXCERPT_LIMIT = 200
_RESULT_HEAD_LIMIT = 200


def _excerpt(text: str) -> str:
    text = " ".join(str(text or "").split())
    if len(text) > _EXCERPT_LIMIT:
        return text[: _EXCERPT_LIMIT - 1].rstrip() + "…"
    return text


def _tool_activity_records(agent_result: Any) -> Tuple[list, list]:
    """Collect the raw records the Go binary summarizes: tool call names in
    call order and bounded heads of tool results. Tool payloads never leave
    the process beyond these heads — the classifier's evidence string is
    assembled in Go from names and failure markers only."""
    names: list = []
    heads: list = []
    if not isinstance(agent_result, dict):
        return names, heads
    messages = agent_result.get("messages")
    if not isinstance(messages, list):
        return names, heads
    for message in messages:
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        if role == "assistant":
            for call in message.get("tool_calls") or []:
                if not isinstance(call, dict):
                    continue
                name = (call.get("function") or {}).get("name")
                if name:
                    names.append(str(name))
        elif role == "tool":
            heads.append(str(message.get("content") or "")[:_RESULT_HEAD_LIMIT])
    return names, heads


def _tool_activity_summary(agent_result: Any) -> str:
    """The compact evidence string for the classifier, assembled by the Go
    binary from the collected records; "" when the turn had no tool activity
    or the bridge is unavailable."""
    names, heads = _tool_activity_records(agent_result)
    if not names and not heads:
        return ""
    from gateway.jev_friction import summarize_tool_activity

    return summarize_tool_activity(names, heads)


class GatewayFrictionRetrospectiveMixin:
    """Detect completed-turn friction via Jev; dry-run unless explicitly armed."""

    def _friction_retrospective_config(self: "GatewayRunner", source) -> Tuple[bool, bool]:
        """(enabled, dry_run) from the profile owning this source."""
        from gateway.run import _load_gateway_config
        from hermes_cli.config import cfg_get
        from utils import is_truthy_value

        home = Path(self._resolve_profile_home_for_source(source))
        config = _load_gateway_config(home / "config.yaml")
        enabled = is_truthy_value(
            cfg_get(config, "papercuts", "retrospective", "enabled"), default=False
        )
        dry_run = is_truthy_value(
            cfg_get(config, "papercuts", "retrospective", "dry_run"), default=True
        )
        return enabled, dry_run

    async def _friction_retrospective_after_turn(
        self: "GatewayRunner",
        *,
        event: Any,
        source: Any,
        session_entry: Any,
        agent_result: Any,
        final_response: str,
        is_internal: bool,
    ) -> None:
        """Run the friction retrospective for one completed exchange.

        Never raises and never blocks the turn pipeline: a bridge failure or
        a negative verdict is a debug log line, a dry-run candidate an INFO
        line, and only an armed (non-dry-run) profile writes to the papercuts
        journal.
        """
        if event is None or source is None:
            return
        message = str(getattr(event, "text", "") or "")
        if (
            is_internal
            or bool(getattr(event, "internal", False))
            or bool(getattr(source, "is_bot", False))
            or not message.strip()
            or message.lstrip().startswith("/")
            or not str(final_response or "").strip()
        ):
            return
        enabled, dry_run = self._friction_retrospective_config(source)
        if not enabled:
            return
        session_id = str(getattr(session_entry, "session_id", "") or "")
        if not session_id:
            return
        tool_activity = _tool_activity_summary(agent_result)
        try:
            from gateway.jev_friction import detect_friction

            result = await self._run_in_executor_with_context(
                lambda: detect_friction(
                    message, final_response, tool_activity=tool_activity
                )
            )
        except Exception as exc:
            logger.debug("friction retrospective failed: %s", type(exc).__name__)
            return
        if not isinstance(result, dict):
            return
        error = str(result.get("error") or "")
        if error:
            logger.debug("friction retrospective unavailable: %s", error)
            return
        if result.get("friction") is not True:
            return
        category = str(result.get("category") or "")
        severity = str(result.get("severity") or "")
        confidence = float(result.get("confidence") or 0.0)
        if dry_run:
            logger.info(
                "friction retrospective (dry-run): would log papercut "
                "category=%s severity=%s confidence=%.2f session=%s",
                category, severity, confidence, session_id,
            )
            return
        try:
            await self._run_in_executor_with_context(
                lambda: self._log_friction_papercut(
                    message=message,
                    final_response=final_response,
                    tool_activity=tool_activity,
                    category=category,
                    severity=severity,
                    confidence=confidence,
                    session_id=session_id,
                    source=source,
                )
            )
        except Exception as exc:
            logger.debug("friction retrospective log failed: %s", type(exc).__name__)

    def _log_friction_papercut(
        self: "GatewayRunner",
        *,
        message: str,
        final_response: str,
        tool_activity: str,
        category: str,
        severity: str,
        confidence: float,
        session_id: str,
        source: Any,
    ) -> None:
        """Log one detected candidate through the papercuts plugin's own handler.

        The draft fields are assembled in Go (the ``[auto]`` marker there
        guarantees a classifier-detected candidate is never mistaken for
        agent-confirmed friction); the plugin's own validation, redaction,
        dedup and turn-limit stay authoritative.
        """
        from gateway.jev_friction import draft_friction_papercut
        from plugins.papercuts import handle_papercuts

        draft = draft_friction_papercut(
            message=message,
            final_response=final_response,
            tool_activity=tool_activity,
            category=category,
            severity=severity,
            confidence=confidence,
            platform=str(getattr(getattr(source, "platform", None), "value", "") or ""),
        )
        if draft is None:
            logger.debug(
                "friction retrospective draft unavailable; papercut skipped "
                "(session=%s)", session_id,
            )
            return
        outcome = handle_papercuts(
            {
                "action": "log",
                "summary": draft["summary"],
                "observed": draft["observed"],
                "suggested_fix": draft["suggested_fix"],
                "severity": severity,
                "category": category,
            },
            session_id=session_id,
        )
        logger.info(
            "friction retrospective logged via papercuts: category=%s severity=%s "
            "confidence=%.2f session=%s outcome=%s",
            category, severity, confidence, session_id, _excerpt(outcome),
        )
