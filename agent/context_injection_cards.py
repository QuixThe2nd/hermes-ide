"""Shared emitters for agent-side progress display: ``context.injected``
cards and the per-provider-call ``llm.calling`` line.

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
import logging
import threading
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
    "spillover": "tool_result",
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


def _emit_llm_call_row(agent: Any, attempt: int) -> bool:
    """Fire one ``llm.calling`` payload; never raises. Subagents stay silent."""
    if getattr(agent, "platform", None) == "subagent":
        return False
    callback = getattr(agent, "tool_progress_callback", None)
    if not callable(callback):
        return False
    try:
        callback(
            "llm.calling", "llm", None,
            {"model": getattr(agent, "model", "") or "", "attempt": attempt},
        )
        return True
    except Exception:
        logger.debug("llm call progress callback failed", exc_info=True)
        return False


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


def emit_llm_call(agent: Any, retry_count: Any) -> bool:
    """Queue one ``llm.calling`` row (model + 1-based attempt); never raises.
    Subagents stay silent; auxiliary calls never pass the emit site. Also
    pins the (request id, attempt) base so transport-level retries inside
    this call continue the count via ``emit_llm_call_retry``."""
    attempt = retry_count + 1 if isinstance(retry_count, int) else 1
    agent._llm_call_progress_base = (
        getattr(agent, "_current_api_request_id", None), attempt)
    return _emit_llm_call_row(agent, attempt)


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
    return _emit_llm_call_row(agent, attempt) if attempt is not None else False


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


def spilled_stub_from_result(result: Any) -> Optional[str]:
    """The persisted-output stub inside a persisted tool result, else None."""
    from tools.tool_result_storage import PERSISTED_OUTPUT_TAG

    if isinstance(result, str):
        return result if PERSISTED_OUTPUT_TAG in result else None
    if isinstance(result, dict):
        for part in (result.get("content") or []):
            if (
                isinstance(part, dict)
                and isinstance(part.get("text"), str)
                and PERSISTED_OUTPUT_TAG in part["text"]
            ):
                return part["text"]
    return None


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
