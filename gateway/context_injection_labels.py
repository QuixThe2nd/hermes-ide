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
import unicodedata
from collections import Counter
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from agent.context_injection_cards import display_model_name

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
    "saved_notes": "📌 Injecting saved notes",
    "goal": "🎯 Injecting standing goal",
    "skill": "📚 Injecting skill",
    "compaction": "🗜️ Injecting conversation summary",
    "steer": "🧭 Injecting steering update",
    "subdirectory": "🗂️ Injecting directory context",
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
CONTEXT_INJECTION_GENERIC_LABEL = "🧠 Injecting context"

# Memory is special-cased: it keeps its dedicated heading (with an optional
# discrete recall count) rather than a table label.
KIND_MEMORY = "memory"

# Recall-start lifecycle line: emitted the moment the recall lookup BEGINS
# (the prefetch blocks the first model call for seconds; the line makes the
# wait legible). Display-only. Mirrors RecallStartLabel in the Go twin; the
# shared table (testdata/labels.json, "recall_start_label") pins both.
CONTEXT_INJECTION_RECALL_START_LABEL = "🧠 Initiating memory recall"

# Per-call LLM progress line: one row per real model API call (each
# iteration, each retry). This is the form without a model name. Twin of
# LLMCallLabel in internal/injectionlabels.
LLM_CALL_LABEL = "📤 Sending to LLM provider"


def llm_call_heading(model: Any, attempt: Any) -> str:
    """Twin of ``LLMCallHeading``: the model without its vendor prefix when
    known, ``retry N`` from the second attempt on."""
    name = display_model_name(model) if isinstance(model, str) else ""
    line = f"📤 Sending to {name}" if name else LLM_CALL_LABEL
    retry = isinstance(attempt, int) and not isinstance(attempt, bool) and attempt > 1
    return f"{line} (retry {attempt})" if retry else line


def llm_call_gate(tool_progress: Any, run_current: Any, interrupted: Any) -> bool:
    """Twin of ``LLMCallGate``: render only with tool progress on, the run
    still current, and no stop landed."""
    return bool(tool_progress) and bool(run_current) and not interrupted


def text_queue_gate(tool_progress: Any, has_queue: Any, native_cards: Any, can_edit: Any) -> bool:
    """Twin of ``TextQueueGate``: False means a queued line would never be shown."""
    return bool(tool_progress and has_queue and can_edit) and not native_cards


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


# ── Trigger row: what started a turn the user did not start ──
# Twin of internal/injectionlabels/trigger.go, which states the contract. The producer of an
# internal event stores ``turn_trigger_from_events(...)`` on it; the turn renders that as the
# first row of its progress card. Display-only.
TURN_TRIGGER_PREFIX = "⏰ Started by: "
_GENERIC_TRIGGER = "an automatic event, not a message"
_TRIGGER_LINES = {
    "watch_match": "a background command printed something I was watching for",
    "watch_disabled": "output watching was switched off for a background command",
    "watch_overflow_tripped": "output watching was paused, too many matches at once",
    "watch_overflow_released": "output watching is back on",
    "loop": "scheduled /loop check",
    "goal": "continuing your goal",
    "restart": "picking up after a restart",
    "handoff": "this session was moved here from the command line",
    "plugin": "a plugin",
}
_TRIGGER_NOUNS = {
    "async_delegation": "background task",
    "completion": "background command",
    "task_failure": "one task in a background batch",
}
_DELEGATION_OUTCOMES = {
    **dict.fromkeys(("completed", "success"), "finished"),
    **dict.fromkeys(("failed", "error", "timeout", "stalled", "rejected"), "failed"),
    **dict.fromkeys(("interrupted", "cancelled"), "stopped"),
}
_COMMAND_OUTCOMES = {"killed": "stopped", "failed_start": "failed", "lost": "unknown"}
_NOTED_OUTCOMES = {"failed": "{} failed", "stopped": "{} stopped", "unknown": "{} with unknown result"}
_TRIGGER_DETAIL_LIMIT = 100


def turn_trigger_from_events(events: Iterable[Any]) -> Dict[str, Any]:
    """The trigger of a turn that delivers *events*, primary first. Never raises: the caller
    would take an error for a failed delivery and deliver the result again."""
    events = [event for event in events if isinstance(event, Mapping)]
    finished = {_text(event.get("delegation_id")) for event in events if event.get("task_failure_notice") is not True}
    # A batch result already counts the task an early failure notice was about.
    events = [event for event in events if event.get("task_failure_notice") is not True
              or (_text(event.get("delegation_id")) or None) not in finished]
    kind = _text(events[0].get("type")) if events else ""
    if kind not in _TRIGGER_NOUNS and not kind.startswith("watch_"):
        return {"kind": "unknown"}
    trigger: Dict[str, Any] = {"kind": kind}
    if kind in _TRIGGER_NOUNS:
        trigger["outcomes"] = [outcome for event in events for outcome in _event_outcomes(event)]
    if len(events) > 1:
        return trigger
    event = events[0]
    if description := _event_description(event):
        trigger["description"] = description
    if event.get("task_failure_notice") is True:
        trigger["kind"] = "task_failure"
    if kind == "completion" and trigger["outcomes"] == ["failed"] and event.get("completion_reason") != "failed_start":
        trigger["exit_code"] = event["exit_code"]
    return trigger


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _event_outcomes(event: Mapping[str, Any]) -> List[str]:
    if event.get("type") == "completion":
        code = event.get("exit_code")
        by_code = "unknown" if type(code) is not int else "failed" if code else "finished"
        return [_COMMAND_OUTCOMES.get(_text(event.get("completion_reason")), by_code)]
    # Per task: a batch's own status says "completed" as soon as one task succeeded.
    results = event.get("results")
    units = [r for r in results if isinstance(r, Mapping)] if isinstance(results, list) else []
    return [_DELEGATION_OUTCOMES.get(_text(unit.get("status")), "unknown") for unit in units or [event]]


def _event_description(event: Mapping[str, Any]) -> str:
    """The caller's description, else the first line of a delegation's real goal."""
    if _text(event.get("description")).strip():
        return event["description"]
    if event.get("type") != "async_delegation" or event.get("role") == "cron_run":
        return ""  # a command has no other safe text; a manual cron run's goal holds the job id
    goal = event.get("goal")
    goals = event["goals"] if isinstance(event.get("goals"), list) else []
    if event.get("task_failure_notice") is True:
        try:
            index = event["results"][0]["task_index"]
            goal = goals[index] if index >= 0 else ""
        except (KeyError, IndexError, TypeError):
            return ""
    elif event.get("is_batch") and goal not in goals:
        return ""  # the made-up "N parallel subagents: ..." goal
    return re.sub(r"^/goal\s+", "", _text(goal).strip()).partition("\n")[0].strip()


def turn_trigger_row(trigger: Optional[Mapping[str, Any]], redact: Callable[[str], str]) -> str:
    """Render *trigger* as one card row; *redact* scrubs secrets before anything is shortened."""
    trigger = trigger or {}
    kind = trigger.get("kind")
    if kind in _TRIGGER_NOUNS:
        line = _outcome_line(_TRIGGER_NOUNS[kind], trigger.get("outcomes") or [], trigger.get("exit_code"))
    elif kind in _TRIGGER_LINES:
        line = _TRIGGER_LINES[kind]
    else:
        return TURN_TRIGGER_PREFIX + _GENERIC_TRIGGER
    if kind == "plugin" and (name := _clean_detail(trigger.get("name"), redact)):
        line = f"plugin {name}"
    detail = _clean_detail(trigger.get("description"), redact)
    return f"{TURN_TRIGGER_PREFIX}{line}: {detail}" if detail else TURN_TRIGGER_PREFIX + line


def _outcome_line(noun: str, outcomes: Sequence[str], exit_code: Optional[int]) -> str:
    counts = Counter(o if o == "finished" or o in _NOTED_OUTCOMES else "unknown" for o in outcomes)
    if len(outcomes) > 1:
        noun = f"{len(outcomes)} {noun}s"
    if len(counts) > 1:
        verb = "finished" if counts["finished"] else "ended"
        notes = ", ".join(note.format(counts[o]) for o, note in _NOTED_OUTCOMES.items() if counts[o])
        return f"{noun} {verb} ({notes})"
    outcome = next(iter(counts), "unknown")
    if outcome == "unknown":
        return f"{noun} ended, result unknown"
    failed_code = outcome == "failed" and len(outcomes) == 1 and exit_code is not None
    return f"{noun} {outcome} (exit code {exit_code})" if failed_code else f"{noun} {outcome}"


def _clean_detail(text: Any, redact: Callable[[str], str]) -> str:
    """Caller-supplied words as one short line a chat client will not act on. Scrubbed twice: some
    patterns need the original line breaks, others the invisible characters gone."""
    if not isinstance(text, str) or not text.strip():
        return ""
    line = redact(_single_line(redact(text))).replace("`", "'").replace("@", "@\u200b")
    line = line.replace("<#", "<\u200b#").replace("<!", "<\u200b!")
    return line if len(line) <= _TRIGGER_DETAIL_LIMIT else line[:_TRIGGER_DETAIL_LIMIT - 1].rstrip(" ") + "…"


_REPLACED_CATEGORIES = {"Cf": "", "Cc": " ", "Cs": "\ufffd"}  # invisible, control, half a surrogate pair


def _single_line(text: str) -> str:
    return " ".join("".join(_REPLACED_CATEGORIES.get(unicodedata.category(c), c) for c in text).split())
