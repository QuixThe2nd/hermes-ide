"""Which old tool results to shorten when a chat resumes after its provider prompt cache expired.

The next request then pays for the whole prompt again whatever it holds, so this is the one moment a
rewrite of sent history costs nothing extra. ``turn_context_compaction`` runs it at turn start.
internal/coldtrim is the Go contract for the decisions; both sides assert its case table.
"""

from __future__ import annotations

import logging
import math
import re
from collections import defaultdict
from functools import partial
from json import JSONDecoder
from typing import Any, Dict, List, NamedTuple, Optional

from agent.context_compressor import (
    _SKILL_VIEW_PRUNE_MIN_CHARS, ContextCompressor, _collect_protected_skill_names, _estimate_msg_budget_tokens,
    _json_dict, _lean_recovery_stub, _rewritten, _skill_pruned_marker, _tool_calls_by_id,
    stamp_db_persisted_markers,
)
from agent.conversation_compression import _compression_lock_holder
from agent.prompt_builder import STEER_MARKER_OPEN
from hermes_state_trim import TrimTarget

logger = logging.getLogger("agent.turn_context")

# By the TTL label this client puts on its cache markers.
_LIFETIME_SECONDS = {"5m": 300, "1h": 3600}
# Long, because the client cannot see how long a cache it did not ask for lives.
_AUTOMATIC_LIFETIME_SECONDS = 3600
_MIN_RESULT_CHARS = 4_000
_KEEP_NEWEST_MESSAGES = 8
_MIN_SAVED_TOKENS = 2_000
_SKILL_TOOL = "skill_view"
_UNTRIMMABLE_TOOLS = {"clarify", "todo", "todo_list"}
# Fallback for plaintext or truncated JSON, not for a decoded tool envelope.
_FAILURE_RE = re.compile(
    r'"exit_code"\s*:\s*-?[1-9]'
    r'|"success"\s*:\s*false'
    r'|"error"\s*:\s*(?:"[^"]|[\[{1-9]|true)'
    r"|Traceback \(most recent call last\)"
    r"|\A\s*Error\b",
    re.ASCII,
)
# ``status`` values with which a tool says that it did not do its work.
_FAILED_STATUSES = frozenset({
    "error", "failed", "timeout", "blocked", "cancelled", "interrupted", "killed", "rejected", "stalled"})
# For a result that starts as JSON but was cut off, so it does not parse.
_FAILED_STATUS_RE = re.compile(rf'"status"\s*:\s*"(?:{"|".join(sorted(_FAILED_STATUSES))})"', re.ASCII)
_UNTRUSTED_HEADER_RE = re.compile(r'\A\s*(?:<untrusted_tool_result source="(?:.+\n)+\n)?')


class Row(NamedTuple):
    """One message of the request about to be sent; ``skill`` is what a skill_view result loaded."""

    role: str
    tool: str
    skill: str
    text: Any


def cache_lifetime(marker_ttl: Optional[str], configured: Any) -> float:
    """Seconds after a reply in which the provider may still hold the prompt.

    ``marker_ttl`` is None on a route where this client adds no cache markers. The provider may still
    cache there, so the operator's ``configured`` number applies, or the default when it is not a finite
    positive number. An unknown marker TTL never expires."""
    if marker_ttl is not None:
        return _LIFETIME_SECONDS.get(marker_ttl, math.inf)
    valid = type(configured) in (int, float) and 0 < configured < math.inf  # a bool is an int subclass
    return configured if valid else _AUTOMATIC_LIFETIME_SECONDS


def cache_expired(lifetime: float, idle_seconds: Optional[float]) -> bool:
    """True only when the provider cache is certainly gone; an unknown time counts as warm."""
    return idle_seconds is not None and idle_seconds > lifetime


def reports_failure(text: str) -> bool:
    """Classify the envelope, not diagnostics inside its printed or returned data."""
    start = _UNTRUSTED_HEADER_RE.match(text).end()
    if not text.startswith("{", start):
        return _FAILURE_RE.search(text[start:]) is not None
    try:
        answer, _ = JSONDecoder().raw_decode(text, start)
    except (ValueError, RecursionError):
        return _FAILURE_RE.search(text, start) is not None or _FAILED_STATUS_RE.search(text, start) is not None
    results = answer.get("results")
    return _failed_fields(answer) or (isinstance(results, list) and any(map(_failed_fields, results)))


def _failed_fields(part: Any) -> bool:
    if not isinstance(part, dict):
        return False
    status, code, error = part.get("status"), part.get("exit_code"), part.get("error")
    return (part.get("success") is False or (type(code) in (int, float) and code != 0)
            or bool(error) or (isinstance(status, str) and status in _FAILED_STATUSES))


def select(rows: List[Row], protected_skills: set[str]) -> List[int]:
    """Indexes of the tool results to shorten, oldest first. The newest messages stay whole."""
    return [i for i, row in enumerate(rows[:-_KEEP_NEWEST_MESSAGES]) if _trimmable(row, protected_skills)]


def _trimmable(row: Row, protected_skills: set[str]) -> bool:
    is_skill = row.tool == _SKILL_TOOL
    return (
        row.role == "tool"
        and row.tool not in _UNTRIMMABLE_TOOLS
        and isinstance(row.text, str)
        and len(row.text) > (_SKILL_VIEW_PRUNE_MIN_CHARS if is_skill else _MIN_RESULT_CHARS)
        and not (is_skill and row.skill.lower() in protected_skills)
        and STEER_MARKER_OPEN not in row.text  # the user's own words, not tool output
        and not reports_failure(row.text)
    )


def worth_committing(saved_tokens: int) -> bool:
    return saved_tokens >= _MIN_SAVED_TOKENS


def note(tool: str, skill: str, chars: int, session_id: str, message_id: int) -> str:
    """Replacement text; the call it names returns the full original from stored row ``message_id``."""
    text = _lean_recovery_stub(tool, chars, session_id, message_id=-message_id)
    return f"{text}\n{_skill_pruned_marker(skill)}" if tool == _SKILL_TOOL and skill else text


def trimming_enabled(agent: Any) -> bool:
    """Whether this agent may rewrite its stored transcript and its model can read the originals back."""
    return (
        getattr(agent, "compression_trim_after_cache_expiry", False) is True
        and bool(agent.compression_enabled)
        and not agent._cache_disabled
        # That server keeps its own history and is sent only the new message.
        and agent.api_mode != "codex_app_server"
        # Another context engine owns its own transcript.
        and isinstance(getattr(agent, "context_compressor", None), ContextCompressor)
        # Every lossy rewrite then has to pass the checkpoint gate, which this pass does not run.
        and not getattr(agent, "compression_checkpoint_required", False)
        and not getattr(agent, "_persist_disabled", False)
        and "session_search" in (getattr(agent, "valid_tool_names", None) or ())
    )


def trim_old_results(agent: Any, messages: List[Dict[str, Any]]) -> Optional[List[Dict[str, Any]]]:
    """Store the notes and return the new live list; ``None`` leaves everything unchanged."""
    rows = _rows(messages)
    protected = _collect_protected_skill_names(messages, len(messages) - _KEEP_NEWEST_MESSAGES)
    chosen = select(rows, protected)
    db, session_id = getattr(agent, "_session_db", None), agent.session_id
    if not chosen or not session_id or not callable(getattr(db, "trim_tool_results", None)):
        return None
    # A detached hygiene worker may be compacting this session; its commit must not race this one.
    holder = _compression_lock_holder(agent)
    locked = False
    try:
        locked = db.try_acquire_compression_lock(session_id, holder)
        return _trim_locked(db, session_id, holder, messages, rows, chosen) if locked else None
    except Exception as exc:
        logger.warning("Cold-cache trim failed; keeping the original transcript: %s", exc)
        return None
    finally:
        if locked:
            db.release_compression_lock(session_id, holder)


def _rows(messages: List[Dict[str, Any]]) -> List[Row]:
    calls: Dict[str, tuple] = {}
    rows = []
    for msg in messages:
        calls.update(_tool_calls_by_id([msg]))  # as we go: some providers reuse tool call ids
        name, args = calls.get(msg.get("tool_call_id") or "", ("", None))
        tool = msg.get("tool_name") or name
        skill = _json_dict(args).get("name") if tool == _SKILL_TOOL else ""
        rows.append(Row(msg.get("role") or "", tool, skill if isinstance(skill, str) else "", msg.get("content")))
    return rows


def _trim_locked(
    db: Any, session_id: str, holder: str, messages: List[Dict[str, Any]], rows: List[Row], chosen: List[int],
) -> Optional[List[Dict[str, Any]]]:
    row_ids = _stored_row_ids(messages, db.get_messages(session_id))
    chosen = [i for i in chosen if i in row_ids]
    targets = []
    saved = 0
    for i in chosen:
        write_note = partial(note, rows[i].tool, rows[i].skill, len(rows[i].text), session_id)
        targets.append(TrimTarget(row_ids[i], rows[i].text, write_note))
        # The id of the kept original is not known yet; any id gives the same estimate.
        shortened = _rewritten(messages[i], write_note(row_ids[i]))
        saved += _estimate_msg_budget_tokens(messages[i]) - _estimate_msg_budget_tokens(shortened)
    if not worth_committing(saved):
        return None

    trimmed = list(messages)
    notes = db.trim_tool_results(session_id, targets, lock_holder=holder)
    for i, target, stored_note in zip(chosen, targets, notes):
        trimmed[i] = {
            **_rewritten(messages[i], stored_note["content"]), "_row_id": target.row_id,
            # Hidden, because the chat history still shows the original there.
            "display_kind": "hidden", "display_metadata": stored_note["display_metadata"]}
    stamp_db_persisted_markers([trimmed[i] for i in chosen])
    logger.info(
        "Cold-cache trim: replaced %d old tool result(s) with notes, ~%s tokens saved (session %s)",
        len(chosen), f"{saved:,}", session_id,
    )
    return trimmed


def _stored_row_ids(messages: List[Dict[str, Any]], stored: List[Dict[str, Any]]) -> Dict[int, int]:
    """Row id behind each live tool result, by index; results whose row is not certain are left out.

    A live message that knows its row matches that row only. The others match by call id and text, which
    can fit several rows when a provider reuses ids. Both lists are in chat order, so the earliest and the
    latest row that fit are looked up in order, and only a result for which they agree has a certain row."""
    known_ids = {row["id"] for row in stored}
    positions: Dict[tuple, List[int]] = defaultdict(list)
    for position, row in enumerate(stored):
        if row["role"] == "tool" and isinstance(row["content"], str):
            positions[row["tool_call_id"], row["content"]].append(position)
    fitting: Dict[int, List[int]] = {}
    for i, msg in enumerate(messages):
        if msg.get("role") == "tool" and isinstance(msg.get("content"), str):
            fits = positions.get((msg.get("tool_call_id"), msg["content"]), [])
            if msg.get("_row_id") in known_ids:
                fits = [position for position in fits if stored[position]["id"] == msg["_row_id"]]
            if fits:
                fitting[i] = fits

    earliest: Dict[int, int] = {}
    taken = -1
    for i, fits in fitting.items():
        position = next((position for position in fits if position > taken), None)
        if position is not None:
            earliest[i] = taken = position
    row_ids: Dict[int, int] = {}
    taken = len(stored)
    for i, fits in reversed(fitting.items()):
        position = next((position for position in reversed(fits) if position < taken), None)
        if position is not None:
            taken = position
            if earliest.get(i) == position:
                row_ids[i] = stored[position]["id"]
    return row_ids
