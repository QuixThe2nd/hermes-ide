"""Shared emitters for agent-side progress display: ``context.injected``
cards and the per-provider-call ``llm.calling`` / ``llm.served`` line.

Display plumbing must never block the model call, and sha-gated cards record
their gate BEFORE the callback fires so a broken presenter cannot re-fire a
card for a fact that already happened. A leaf module (no agent imports), so
every chokepoint can reach it without cycles.

The builders and detectors are thin twins of the canonical Go contract in
internal/injectionlabels, pinned by the shared table
(internal/injectionlabels/testdata/labels.json) and the running
cmd/injectionlabels binary in tests/gateway/test_context_injection_labels.py.
"""

from __future__ import annotations

import hashlib
import itertools
import logging
import re
import threading
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("run_agent")

# Last hash announced per session id, in process scope: the gateway process
# outlives its per-turn agents (the api_server creates a fresh agent per
# turn), so instance state alone would re-announce an unchanged payload every
# turn. Bounded FIFO — an evicted long-idle session simply re-announces once,
# like a restart.
_SESSION_CARD_SHAS: Dict[str, str] = {}
_SESSION_CARD_SHAS_LOCK = threading.Lock()
_SESSION_CARD_SHAS_MAX = 1024


def session_card_sha(session_id: Any) -> Optional[str]:
    """Last hash announced for *session_id* (None if unseen)."""
    if not isinstance(session_id, str) or not session_id.strip():
        return None
    with _SESSION_CARD_SHAS_LOCK:
        return _SESSION_CARD_SHAS.get(session_id.strip())


def remember_session_card_sha(session_id: Any, sha: str) -> None:
    """Record an announced hash for *session_id* (no-op for session-less agents)."""
    if not isinstance(session_id, str):
        return
    key = session_id.strip()
    if not key:
        return
    with _SESSION_CARD_SHAS_LOCK:
        _SESSION_CARD_SHAS[key] = sha
        while len(_SESSION_CARD_SHAS) > _SESSION_CARD_SHAS_MAX:
            _SESSION_CARD_SHAS.pop(next(iter(_SESSION_CARD_SHAS)))


def session_card_unseen(session_id: Any, sha: str) -> bool:
    """True when *sha* was never announced for *session_id* (and records it).

    Records BEFORE the caller's callback fires, so a presenter that raises
    cannot retry a card whose underlying fact already happened.
    """
    if session_card_sha(session_id) == sha:
        return False
    remember_session_card_sha(session_id, sha)
    return True


# Provenance per card kind — mirrors the builders in internal/injectionlabels
# (cards.go), which the shared table pins against this module.
_CARD_SOURCES = {
    "steer": "user",
    "subdirectory": "tool_result",
    "compaction": "session",
    "goal": "session",
    "skill": "session",
    "session": "session",
}


def event_card(kind: str, content: str, detail: str = "") -> Dict[str, Any]:
    """The ``context.injected`` payload for one injected fact of *kind*.

    *detail* names WHAT the kind carried (the invoked skill's name) and lands
    in ``meta``.
    """
    payload: Dict[str, Any] = {
        "content": content,
        "injected_chars": len(content),
        "sources": [_CARD_SOURCES[kind]],
        "kinds": [kind],
    }
    if detail:
        payload["meta"] = {kind: detail}
    return payload


# Human-readable session-inventory rows — mirrors SectionRowLabels /
# RenderSectionRow and the EphemeralRow/ToolSchemasRow constants in
# internal/injectionlabels/cards.go; the shared table
# (testdata/labels.json, "section_row_labels") pins both twins byte-for-byte
# so they cannot drift. A "<kind>:<detail>" key wins over the bare kind
# (identity's soul/default split); "{detail}" in a template substitutes the
# manifest row's detail.
SECTION_ROW_LABELS = {
    "identity:soul": "🪪 SOUL.md",
    "identity": "🪪 Default identity",
    "docs": "📖 Hermes docs pointer",
    "guidance": "📏 Guidance ({detail} rules)",
    "skills_index": "📚 Skills index",
    "auto_skills": "📚 Auto-loaded skills ({detail})",
    "coding_brief": "💻 Coding brief",
    "caller_system": "🧵 Caller system prompt",
    "context_files": "🗂️ Project context (AGENTS.md)",
    "workspace": "🏗️ Workspace snapshot",
    "environment": "🌍 Environment probe",
    "bot_mode": "🤖 Bot-mode protocol",
    "profile": "👤 Profile",
    "platform": "💬 Platform ({detail})",
    "plugins": "🧩 Plugin prompt sections ({detail})",
    "timestamp": "🕐 Timestamp",
    "runtime_env": "⚙️ Runtime environment",
}
EPHEMERAL_ROW = "🧵 Session context (ephemeral)"
TOOL_SCHEMAS_ROW = "🔧 {count} tool schemas"


def render_section_row(kind: str, detail: str = "") -> str:
    """One human-readable inventory row for a manifest ``(kind, detail)`` pair.

    Unknown kinds keep the raw ``kind`` / ``kind (detail)`` rendering so
    future manifest rows stay additive-safe.
    """
    kind = str(kind)
    detail = detail or ""
    if detail:
        specific = SECTION_ROW_LABELS.get(f"{kind}:{detail}")
        if specific is not None:
            return specific
        template = SECTION_ROW_LABELS.get(kind)
        if template is not None:
            return template.replace("{detail}", detail)
        return f"{kind} ({detail})"
    return SECTION_ROW_LABELS.get(kind, kind)


def emit_card(agent: Any, payload: dict) -> bool:
    """Fire one prebuilt ``context.injected`` payload; never raises."""
    callback = getattr(agent, "tool_progress_callback", None)
    if not callable(callback):
        return False
    try:
        callback("context.injected", "context", None, payload)
        return True
    except Exception:
        logger.debug("injection card progress callback failed", exc_info=True)
        return False


@dataclass
class _LLMCall:
    """Twin of Go ``LLMCall``, plus the agent that sent it."""

    agent: Any
    id: int
    route: Tuple[str, str, str]  # requested model, base URL, provider
    attempt: int
    shown: str


# The announced request the running code belongs to. A request's worker thread runs in a
# copy of this context, so a late response still finds its own call, not the newest one.
_LLM_CALL: ContextVar[Optional[_LLMCall]] = ContextVar("hermes_llm_call", default=None)
_LLM_CALL_IDS = itertools.count(1)
_SNAPSHOT_DATE = re.compile(r"-[0-9]{4}(-[0-9]{2}-[0-9]{2}|[0-9]{4})")


def display_model_name(model: str) -> str:
    """Twin of ``DisplayModelName``: the name without vendor and router prefixes."""
    model = model.strip()
    return model.rsplit("/", 1)[-1] or model


def same_model(a: str, b: str) -> bool:
    """Twin of ``SameModel``: equal names, or one is the other's dated snapshot."""
    short, long = sorted((display_model_name(a).lower(), display_model_name(b).lower()), key=len)
    return short == long or bool(
        short and long.startswith(short) and _SNAPSHOT_DATE.fullmatch(long, len(short)))


def _served_models(agent: Any) -> Dict[Tuple[str, str, str], str]:
    """The model that last served each route this agent has sent to."""
    served = getattr(agent, "_served_model_by_route", None)
    if not isinstance(served, dict):
        served = agent._served_model_by_route = {}
    return served


def _fire_llm_line(event: str, call: _LLMCall) -> bool:
    """Fire one progress-line payload; never raises. Subagents stay silent."""
    if getattr(call.agent, "platform", None) == "subagent":
        return False
    callback = getattr(call.agent, "tool_progress_callback", None)
    if not callable(callback):
        return False
    try:
        callback(event, "llm", None, {"model": call.shown, "attempt": call.attempt, "call": call.id})
        return True
    except Exception:
        logger.debug("llm call progress callback failed", exc_info=True)
        return False


def _announce_llm_call(agent: Any, route: Tuple[str, str, str], attempt: int) -> bool:
    """Twin of ``ServedModels.Announce``: expect the model that last served this route."""
    call = _LLMCall(agent, next(_LLM_CALL_IDS), route, attempt, _served_models(agent).get(route) or route[0])
    _LLM_CALL.set(call)
    return _fire_llm_line("llm.calling", call)


def _llm_route(agent: Any, model: Any = None) -> Tuple[str, str, str]:
    model = model or getattr(agent, "model", None)
    return (model if isinstance(model, str) else "",
            str(getattr(agent, "base_url", None) or ""), str(getattr(agent, "provider", None) or ""))


def note_served_model(agent: Any, served: str, deployment: bool = False) -> bool:
    """Twin of ``ServedModels.Served``: a response to the current call named its
    model. Remember it for the route and correct the call's line if it differs."""
    call = _LLM_CALL.get()
    if call is None or call.agent is not agent:
        return False
    name, requested = display_model_name(served), display_model_name(call.route[0])
    if not name or (not deployment and name.lower() == requested.lower()):
        return False
    if same_model(name, requested):
        name = requested
    same = same_model(name, call.shown)
    if same:
        name = call.shown  # keep the spelling on the line for the next call too
    _served_models(agent)[call.route] = call.shown = name
    return not same and _fire_llm_line("llm.served", call)


def end_llm_call() -> None:
    """The announced call returned: a later response is not its response."""
    _LLM_CALL.set(None)


def llm_call_retry_attempt(base_request_id: Any, current_request_id: Any,
                           base_attempt: Any, extra: Any) -> Optional[int]:
    """Twin of ``LLMCallRetryAttempt``: the continued attempt number for a
    transport-level retry inside one announced call, else ``None``. The
    retry must belong to the request the outer row announced (same,
    non-empty request id) and be a genuine re-send (``extra`` >= 1)."""
    for value in (base_attempt, extra):
        if not isinstance(value, int) or isinstance(value, bool) or value < 1:
            return None
    if not base_request_id or base_request_id != current_request_id:
        return None
    return base_attempt + extra


def emit_llm_call(agent: Any, retry_count: Any, model: Any = None) -> bool:
    """Queue one ``llm.calling`` row (model + 1-based attempt); never raises.
    ``model`` is the one in the request, which can differ from ``agent.model``.
    Subagents stay silent; auxiliary calls never pass the emit site. Also
    pins the (request id, attempt) base so transport-level retries inside
    this call continue the count via ``emit_llm_call_retry``."""
    attempt = retry_count + 1 if isinstance(retry_count, int) else 1
    agent._llm_call_progress_base = (
        getattr(agent, "_current_api_request_id", None), attempt)
    return _announce_llm_call(agent, _llm_route(agent, model), attempt)


def emit_llm_call_retry(agent: Any, extra_attempt: Any) -> bool:
    """Queue the ``llm.calling`` row for a transport-level retry INSIDE an
    announced call (a stream reconnect); never raises. Silent unless
    ``emit_llm_call`` pinned this request's base — auxiliary calls never
    pin — and the attempt continues from the outer retry count."""
    base = getattr(agent, "_llm_call_progress_base", None)
    if not (isinstance(base, tuple) and len(base) == 2):
        return False
    attempt = llm_call_retry_attempt(
        base[0], getattr(agent, "_current_api_request_id", None), base[1], extra_attempt)
    if attempt is None:
        return False
    call = _LLM_CALL.get()
    route = call.route if call is not None and call.agent is agent else _llm_route(agent)
    return _announce_llm_call(agent, route, attempt)


def session_inventory_card(
    sections: list,
    *,
    ephemeral: bool = False,
    tool_count: int = 0,
) -> Tuple[Dict[str, Any], str]:
    """The once-per-shape session-context card and its sha gating key.

    One line per manifest section, rendered through ``SECTION_ROW_LABELS``,
    then the ephemeral and tool-schema rows. Blank content means nothing to
    announce.
    """
    rows: List[str] = [render_section_row(kind, detail) for kind, detail in sections]
    if ephemeral:
        rows.append(EPHEMERAL_ROW)
    if tool_count > 0:
        rows.append(TOOL_SCHEMAS_ROW.format(count=tool_count))
    content = "\n".join(rows)
    return event_card("session", content), hashlib.sha256(content.encode("utf-8")).hexdigest()


def new_compaction_summary(before: Any, after: Any) -> Optional[str]:
    """The first summary row in *after* not already present in *before*.

    None when nothing new landed: skip paths and byte-identical preserved
    summaries stay silent.
    """
    from agent.context_compressor import ContextCompressor

    if not isinstance(after, list):
        return None
    before_texts = (
        {m.get("content") for m in before if isinstance(m, dict)}
        if isinstance(before, list)
        else set()
    )
    for message in after:
        if not ContextCompressor._is_context_summary_message(message):
            continue
        content = message.get("content")
        if content in before_texts:
            continue
        return str(content or "")
    return None
