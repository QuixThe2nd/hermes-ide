"""Kind taxonomy and heading labels for context-injection progress cards.

Producers tag each injected segment with a *kind*; the ``context.injected``
payload carries the ordered list as ``kinds`` and the gateway renders one
sentence-cased heading line per kind. ``kinds`` is additive display metadata:
it never changes the API-bound bytes, and a payload without it (legacy
producers, or a segment nobody classifies) renders the generic heading —
unclassifiable bytes are never given a specific label they may not deserve.

Tagged turn notes are ``(kind, text)`` pairs staged through the sidecar-notes
channel; legacy plain-string entries keep working (kind ``None``). The staged
notes persist through session state, where a JSON round-trip hands the pairs
back as plain 2-lists, so both shapes classify.
"""

from __future__ import annotations

import re
from typing import Any, Iterable, List, Mapping, Optional, Sequence, Tuple

# Injection kinds the display layer knows a specific heading for. Anything
# else (or ``None``) renders the generic heading.
CONTEXT_INJECTION_KIND_LABELS = {
    "message_id": "📎 Injecting message id",
    "restart": "🔁 Injecting restart notice",
    "session_reset": "🆕 Injecting session reset",
    "intro": "👋 Injecting intro",
    "surface_switch": "🔀 Injecting surface switch",
    "plugin": "🧩 Injecting plugin context",
    "process": "🖥️ Injecting process info",
    "code_delta": "📝 Injecting code delta",
    "session": "🗺️ Injecting session context",
    "goal": "🎯 Injecting standing goal",
    "skill": "📚 Injecting skill",
    "compaction": "🗜️ Injecting conversation summary",
    "steer": "🧭 Injecting steering update",
    "subdirectory": "🗂️ Injecting directory context",
    "spillover": "📦 Large tool result saved to disk",
}

# Kinds whose meta detail REPLACES the generic tail of the label instead of
# suffixing it: "🗂️ Injecting pkg/AGENTS.md" names the loaded file, where
# "🗂️ Injecting directory context (pkg/AGENTS.md)" buries it. Blank or
# absent detail falls back to the table label. Mirrors KindDetailTemplates
# in the Go twin; the shared table (testdata/labels.json,
# "kind_detail_templates") pins both byte-for-byte.
CONTEXT_INJECTION_KIND_DETAIL_TEMPLATES = {
    "subdirectory": "🗂️ Injecting {detail}",
}
CONTEXT_INJECTION_SPILLOVER_CONTINUATION_LABEL = "📄 Large tool result saved to disk (continued)"
CONTEXT_INJECTION_GENERIC_LABEL = "🧠 Injecting context"

# Memory is special-cased: it keeps its dedicated heading (with an optional
# discrete recall count) rather than a table label.
KIND_MEMORY = "memory"

# Recall-start lifecycle line: emitted the moment the recall lookup BEGINS
# (the prefetch blocks the first model call for seconds; the line makes the
# wait legible). Display-only. Mirrors RecallStartLabel in the Go twin; the
# shared table (testdata/labels.json, "recall_start_label") pins both.
CONTEXT_INJECTION_RECALL_START_LABEL = "🧠 Initiating memory recall"

# Per-call LLM progress line: one row per real model API call (every
# turn-loop iteration and every retry of a failed call), rendered through
# the same progress card as the tool-progress and context-injection lines.
# Display-only. Mirrors LLMCallLabel/LLMCallHeading in the Go twin; the
# shared table (testdata/labels.json, "llm_call_label" / "llm_call_cases")
# pins both byte-for-byte.
LLM_CALL_LABEL = "📤 Sending to LLM provider"


def llm_call_heading(model: Any, attempt: Any) -> str:
    """One ``📤 Sending to LLM provider`` line: the model named when known,
    ``retry N`` suffixed from the second attempt on. Empty model never
    leaves empty parentheses. Mirrors ``LLMCallHeading`` in the Go twin."""
    details: List[str] = []
    if isinstance(model, str) and model:
        details.append(model)
    if isinstance(attempt, int) and not isinstance(attempt, bool) and attempt > 1:
        details.append(f"retry {attempt}")
    return f"{LLM_CALL_LABEL} ({', '.join(details)})" if details else LLM_CALL_LABEL


def llm_call_gate(tool_progress: Any, run_current: Any, interrupted: Any) -> bool:
    """Whether the per-call line renders: tool progress on for the session
    (``display.tool_progress``), the owning run still current (a superseded
    turn never speaks), and no stop landed. Display-only. Mirrors
    ``LLMCallGate`` in the Go twin; the shared table
    (``llm_call_gate_cases``) pins both."""
    return bool(tool_progress) and bool(run_current) and not interrupted


def _memory_heading(recalled_count: Any) -> str:
    if (
        isinstance(recalled_count, int)
        and not isinstance(recalled_count, bool)
        and recalled_count > 0
    ):
        return (
            f"🧠 Injecting {recalled_count} memory"
            if recalled_count == 1
            else f"🧠 Injecting {recalled_count} memories"
        )
    return "🧠 Injecting memory"


def _format_heading(label: str, detail: Any) -> str:
    """One table label with its optional meta detail: ``label (detail)``.

    Blank detail renders the bare label, so a producer without a name never
    renders empty parentheses. Mirrors ``FormatHeading`` in the Go twin.
    """
    return f"{label} ({detail})" if isinstance(detail, str) and detail else label


def _format_kind_heading(kind: str, label: str, detail: Any) -> str:
    """One kind's heading: the detail template when the kind has one and a
    detail was carried, else the plain ``label (detail)`` suffix.
    ``detail`` substitutes verbatim — ``str.format`` never re-interprets the
    argument's own braces. Mirrors ``FormatKindHeading`` in the Go twin."""
    template = CONTEXT_INJECTION_KIND_DETAIL_TEMPLATES.get(kind)
    if template and isinstance(detail, str) and detail:
        return template.format(detail=detail)
    return _format_heading(label, detail)


def context_injection_heading_lines(
    kinds: Optional[Sequence[Optional[str]]],
    *,
    memory_sourced: bool,
    recalled_count: Any = None,
    meta: Optional[Mapping[str, str]] = None,
) -> List[str]:
    """Ordered heading lines for an injection payload's kinds.

    ``kinds`` empty/None is the legacy shape: derive from ``memory_sourced``
    exactly as the pre-kinds formatter did. Unknown or ``None`` kinds render
    the generic heading; duplicate OUTPUT lines render once.

    ``meta`` optionally maps a kind to the detail naming WHAT it carried (the
    skill's name, the loaded hint file's path); the kind's label renders
    suffixed ``(detail)``, or through the kind's detail template when it has
    one. Memory ignores meta (its recall count already speaks), and meta on
    an unclassifiable kind drops with the label.
    """
    if not kinds:
        return [_memory_heading(recalled_count)] if memory_sourced else [
            CONTEXT_INJECTION_GENERIC_LABEL
        ]
    meta = meta if isinstance(meta, Mapping) else {}
    lines: List[str] = []
    for kind in kinds:
        if kind == KIND_MEMORY:
            line = _memory_heading(recalled_count)
        elif isinstance(kind, str) and kind:
            label = CONTEXT_INJECTION_KIND_LABELS.get(kind)
            if label is not None:
                line = _format_kind_heading(kind, label, meta.get(kind))
            else:
                # Unknown kind: unclassifiable bytes never get a specific
                # label they may not deserve, and its meta drops with it.
                line = CONTEXT_INJECTION_GENERIC_LABEL
        else:
            line = CONTEXT_INJECTION_GENERIC_LABEL
        if line not in lines:
            lines.append(line)
    return lines


# Anchors for classify_user_message_injection — the exact bytes the goal loop
# and the skill-command builder emit (hermes_cli/goals.py CONTINUATION_PROMPT_*
# templates; agent/skill_commands.py build_skill_invocation_message).
# Prefix/substring anchors, not a parser: the scaffolding bytes are stable by
# contract. Mirrors ClassifyUserMessage in the Go twin.
_GOAL_CONTINUATION_PREFIX = "[Continuing toward your standing goal"
_SKILL_INVOCATION_OPEN = '[IMPORTANT: The user has invoked the "'

# Shared-session sender wrapper the gateway prepends when no trusted
# Discord block anchors the strip (gateway/run_inbound.py
# _prefix_inbound_sender_context): "[label] ". Same structural form as
# _SENDER_WRAPPER_RE in agent/memory_provider.py. The goal loop's queued
# continuation picks up this wrapper in shared multi-user sessions, so the
# goal anchor below also matches right after exactly ONE leading wrapper
# (str.startswith at the wrapper's end offset — no re-anchored regex).
# Anything else leading fails closed: after one peel the remainder must
# open with the goal prefix itself, so a second wrapper — or a user's own
# bracket tags — can never misattribute typed text to the goal loop.
_SENDER_WRAPPER_RE = re.compile(r'^\[[^\]\n]+\] ')


def classify_user_message_injection(text: Any) -> Tuple[Optional[str], str]:
    """Anchor a clean user message to the subsystem that assembled it.

    Returns ``("goal", "")`` for standing-goal continuations,
    ``("skill", "<skill name>")`` for skill slash-command bodies, and
    ``(None, "")`` for a message the user typed themselves. Goal beats
    skill: the goal-continuation templates never embed the skill note, so
    the prefix check is unambiguous. The goal anchor matches at the start
    of the text, or right after exactly ONE leading ``[label] `` sender
    wrapper — the shared-session prefix the goal loop's queued
    continuation picks up. A second wrapper already fails closed: the
    remainder then starts with ``[b] ``, not the goal prefix.
    """
    if not isinstance(text, str) or not text:
        return (None, "")
    if text.startswith(_GOAL_CONTINUATION_PREFIX):
        return ("goal", "")
    wrapper = _SENDER_WRAPPER_RE.match(text)
    if wrapper is not None and text.startswith(_GOAL_CONTINUATION_PREFIX, wrapper.end()):
        return ("goal", "")
    open_at = text.find(_SKILL_INVOCATION_OPEN)
    if open_at >= 0:
        rest = text[open_at + len(_SKILL_INVOCATION_OPEN):]
        close_at = rest.find('"')
        if close_at > 0:
            return ("skill", rest[:close_at])
    return (None, "")


def triggering_message_id_kind(content: Any, message_id: Any) -> Optional[str]:
    """Classify the Discord triggering-id note no producer tag can reach.

    The note is composed into the inbound message text at intake time
    (``run_inbound.discord_triggering_note``), long before any agent or
    sidecar-notes channel exists — tagging it would mean re-injecting its
    bytes. So the display layer recognizes the note by anchored equality with
    the exact bytes reconstructed from the event's known message id: a
    mismatched id (or any other leading text) never matches. This is the one
    sanctioned classification of rendered bytes, and it is narrower than any
    prefix heuristic.
    """
    if not message_id or not isinstance(content, str):
        return None
    try:
        from gateway.run_inbound import discord_triggering_note
    except Exception:
        return None
    return "message_id" if content.startswith(discord_triggering_note(message_id)) else None


# ---------------------------------------------------------------------------
# Tagged turn notes
# ---------------------------------------------------------------------------


def tag_turn_note(kind: Optional[str], text: str) -> Tuple[Optional[str], str]:
    """Stage a sidecar note with its injection kind for the progress card."""
    return (kind, text)


def _tagged_entry(entry: Any) -> Optional[Tuple[Any, Any]]:
    """A staged ``(kind, text)`` entry; tuple or the list a JSON round-trip
    left behind. Anything else is a legacy plain string."""
    if isinstance(entry, tuple) and len(entry) == 2:
        return entry
    if isinstance(entry, list) and len(entry) == 2:
        return (entry[0], entry[1])
    return None


def turn_note_text(entry: Any) -> str:
    """Note bytes of a staged entry; ``""`` for junk shapes."""
    if isinstance(entry, str):
        return entry
    pair = _tagged_entry(entry)
    if pair is not None and isinstance(pair[1], str):
        return pair[1]
    return ""


def turn_note_kind(entry: Any) -> Optional[str]:
    """Injection kind of a staged entry; ``None`` for legacy strings."""
    pair = _tagged_entry(entry)
    if pair is not None:
        kind = pair[0]
        return kind if isinstance(kind, str) and kind else None
    return None


def join_turn_notes(entries: Iterable[Any]) -> Tuple[str, List[Optional[str]]]:
    """Join staged notes to ``(joined_text, kinds)`` — kinds align 1:1 with the
    entries, in staging order. The text is exactly the legacy
    ``"\\n\\n".join`` over the note texts (empty texts included), so the
    model-facing bytes are byte-identical with and without tagging."""
    materialized = list(entries)
    texts = [turn_note_text(entry) for entry in materialized]
    kinds = [turn_note_kind(entry) for entry in materialized]
    return "\n\n".join(texts), kinds
