"""Per-response *served model* capture for routing proxies (#54864).

A LiteLLM-style proxy answers with the configured alias in the body's ``model`` field and puts
the deployment it really routed to in response headers (``x-litellm-model-name`` first, then
``x-litellm-model-id``, else ``x-litellm-model-api-base``). Values that are not human-displayable
(purely numeric hashes, URLs) are skipped in favor of the next header; if no value is displayable,
nothing is captured and any previously captured value is preserved. The SDKs' parsed objects
drop headers, so capture has two sources: an ``httpx`` response hook on the clients Hermes builds for
the agent, and ``capture_served_model_from_stream`` for Codex streams that retain their opening
``httpx`` response. Capture stores only displayable values that do not echo the requested model
alias in ``agent.last_served_model``; a previously captured value is preserved when a later event
carries no usable value, so stream-event capture is not cleared by a bare 200.
Consumers: ``agent/turn_finalizer.py``
(result ``served_model`` / ``requested_model``), the opt-in gateway footer field
``served_model`` (``gateway/runtime_footer.py``), and the live progress line, which is told
separately (``note_served_model``) because it needs a model name and never a deployment id.
Fail-open everywhere.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Optional

from agent.context_injection_cards import note_served_model

logger = logging.getLogger(__name__)

SERVED_MODEL_HEADERS: tuple[str, ...] = (
    "x-litellm-model-name",
    "x-litellm-model-id",
    "x-litellm-model-api-base",
)
_HOOK_MARK = "_hermes_served_model_hook"


def is_displayable_served_model(value: str) -> bool:
    lower = value.lower()
    if lower.startswith("http://") or lower.startswith("https://"):
        return False
    if re.fullmatch(r"[0-9a-fA-F]{32,}", value):
        return False
    return any(c.isalpha() for c in value)


def store_served_model(agent: Any, value: Any) -> None:
    """Store a displayable served model unless it echoes the requested alias."""
    if not isinstance(value, str):
        return
    served_model = value.strip()
    if not served_model or not is_displayable_served_model(served_model):
        return
    requested = str(getattr(agent, "model", "") or "").strip()
    if requested and served_model.rsplit("/", 1)[-1].casefold() == requested.rsplit("/", 1)[-1].casefold():
        return
    agent.last_served_model = served_model


def served_model_from_headers(headers: Any) -> Optional[str]:
    """Return the first displayable non-empty served-model header, if any."""
    if headers is None or not hasattr(headers, "get"):
        return None
    for name in SERVED_MODEL_HEADERS:
        value = headers.get(name)
        if value not in (None, ""):
            stripped = str(value).strip()
            if stripped and is_displayable_served_model(stripped):
                return stripped
    return None


def _capture_from_headers(agent: Any, headers: Any) -> None:
    store_served_model(agent, served_model_from_headers(headers))
    name = headers.get(SERVED_MODEL_HEADERS[0]) if hasattr(headers, "get") else None
    if isinstance(name, str) and is_displayable_served_model(name.strip()):
        note_served_model(agent, name, deployment=True)


def capture_served_model_from_stream(agent: Any, stream: Any) -> None:
    """Capture the served model from a stream's retained opening ``httpx`` response."""
    try:
        _capture_from_headers(agent, getattr(getattr(stream, "response", None), "headers", None))
    except Exception:
        logger.debug("served-model stream header capture skipped", exc_info=True)


def capture_served_model_from_event(agent: Any, event: Any) -> None:
    """Capture the model a Responses stream event names, on itself or on its ``response``."""
    try:
        model = _event_field(event, "model")
        if not isinstance(model, str):
            model = _event_field(_event_field(event, "response"), "model")
        store_served_model(agent, model)
        if isinstance(model, str) and is_displayable_served_model(model.strip()):
            note_served_model(agent, model)
    except Exception:
        logger.debug("served-model event capture skipped", exc_info=True)


def install_served_model_capture(agent: Any, client: Any) -> None:
    """Register the response hook on *client*'s ``httpx`` transport (idempotent per client)."""
    http_client = getattr(client, "_client", None)
    hooks = getattr(http_client, "event_hooks", None)
    if not isinstance(hooks, dict):
        return
    if any(getattr(h, _HOOK_MARK, False) for h in hooks.get("response", ())):
        return

    def _on_response(response: Any) -> None:
        try:
            if 200 <= int(getattr(response, "status_code", 0)) < 300:
                _capture_from_headers(agent, getattr(response, "headers", None))
        except Exception:
            logger.debug("served-model header capture skipped", exc_info=True)

    setattr(_on_response, _HOOK_MARK, True)
    try:
        # httpx copies on assignment; rebuild the mapping instead of mutating the live list.
        http_client.event_hooks = {**hooks, "response": [*hooks.get("response", ()), _on_response]}
    except Exception:
        logger.debug("served-model hook install skipped", exc_info=True)


def result_model_fields(agent: Any) -> dict[str, Optional[str]]:
    """``requested_model`` / ``served_model`` for the turn result: the proxy header when the
    last response carried one, else Hermes' own fallback route (primary → active model)."""
    served = getattr(agent, "last_served_model", None)
    requested = agent.model
    if not served and getattr(agent, "_fallback_activated", False):
        primary = str((getattr(agent, "_primary_runtime", None) or {}).get("model") or "").strip()
        if primary and primary != agent.model:
            requested, served = primary, agent.model
    return {"requested_model": requested, "served_model": served or None}


# ---------------------------------------------------------------------------
# Router-reported reasoning effort (``router_reasoning`` routes)
# ---------------------------------------------------------------------------

# Router vocabularies are open (a proxy may invent levels beyond
# low/medium/high), so validation is shape-only: short lowercase token.
_EFFORT_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}\Z")


def store_served_reasoning_effort(agent: Any, value: Any) -> None:
    """Store a router-reported reasoning effort; junk never clobbers a prior value."""
    if not isinstance(value, str):
        return
    effort = value.strip().lower()
    if not _EFFORT_RE.fullmatch(effort):
        return
    agent.last_served_reasoning_effort = effort


def served_reasoning_effort(agent: Any) -> Optional[str]:
    """Return the last router-reported reasoning effort, or None when unknown."""
    value = getattr(agent, "last_served_reasoning_effort", None)
    return value if isinstance(value, str) and value else None


def reset_served_reasoning_effort(agent: Any) -> None:
    """Clear the captured effort at the start of a new Responses stream.

    The value is per-response, not per-agent: without the reset a prior turn's
    ``"high"`` would leak into the footer of a following response whose router
    reported no effort at all."""
    agent.last_served_reasoning_effort = None


def _event_field(obj: Any, name: str) -> Any:
    if isinstance(obj, dict):
        return obj.get(name)
    return getattr(obj, name, None)


def capture_served_reasoning_effort_from_event(agent: Any, event: Any) -> None:
    """Capture ``response.reasoning.effort`` from a terminal Responses stream event."""
    try:
        if _event_field(event, "type") != "response.completed":
            return
        response = _event_field(event, "response")
        reasoning = _event_field(response, "reasoning")
        store_served_reasoning_effort(agent, _event_field(reasoning, "effort"))
    except Exception:
        logger.debug("served-effort stream capture skipped", exc_info=True)
