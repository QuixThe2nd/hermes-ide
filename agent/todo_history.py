"""The to-do list as recorded in a transcript: find the newest one, and keep it across rewrites.

A fresh ``AIAgent`` rebuilds its list from the newest paired to-do result, so that result is the
only durable copy. Whatever rewrites a transcript has to keep the list :func:`latest_todo_result`
finds unchanged. Compaction does that by carrying the real call/result pair instead of a second
representation, so rebuilding has one format and one forgery check (GHSA-5g4g-6jrg-mw3g).
"""

from __future__ import annotations

import json
import logging
from typing import Any, Dict, List, NamedTuple, Optional

from agent.message_sanitization import coalesce_tool_call_id
from tools.todo_tool import MAX_TODO_RESULT_CHARS, TODO_TOOL_NAMES

logger = logging.getLogger(__name__)

# In-memory only (underscore keys reach neither the wire nor the DB): tells a pair inserted by
# compaction from a tool exchange the model still has to continue.
TODO_CARRY_KEY = "_todo_carry_synthetic"


class TodoResult(NamedTuple):
    """The newest rebuildable to-do result of a transcript."""

    index: int  # position of the tool row
    call: Any  # the matching tool_calls entry
    text: str  # the JSON alone, without notices appended to the tool result
    todos: List[Dict[str, Any]]
    revision: int


def _call_name(call: Any) -> str:
    function = call.get("function") if isinstance(call, dict) else getattr(call, "function", None)
    name = function.get("name") if isinstance(function, dict) else getattr(function, "name", None)
    return name if isinstance(name, str) else ""


def _paired_todo_call(history: List[Dict[str, Any]], tool_index: int) -> Optional[Any]:
    """The to-do call answered by the tool row at ``tool_index``, or None when it is not paired: the
    nearest prior assistant row must hold it, with no ``user``/``system`` row in between."""
    call_id = history[tool_index].get("tool_call_id")
    if not call_id:
        return None
    for index in range(tool_index - 1, -1, -1):
        role = history[index].get("role")
        if role in {"user", "system"}:
            return None
        if role == "assistant":
            calls = history[index].get("tool_calls")
            return next(
                (call for call in calls if coalesce_tool_call_id(call) == call_id and _call_name(call) in TODO_TOOL_NAMES),
                None,
            ) if isinstance(calls, list) else None
    return None


def _parse_result(content: str) -> Optional[tuple[str, List[Dict[str, Any]], int]]:
    """``(json_text, todos, revision)`` of a to-do result, or None when it records no list."""
    if '"todos"' not in content:  # cheap pre-filter before parsing
        return None
    text = content.lstrip()
    try:
        # Steers, budget notices and hints are appended after the JSON.
        data, end = json.JSONDecoder().raw_decode(text)
    except ValueError:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("todos"), list):
        return None
    try:
        revision = max(0, int(data.get("revision", 1) or 0))
    except (TypeError, ValueError):
        revision = 1
    if not data["todos"] and not revision:
        # Every write bumps the revision, so this is a read of a store that was never filled,
        # not a deliberate clear.
        return None
    return text[:end], data["todos"], revision


def latest_todo_result(history: List[Dict[str, Any]]) -> Optional[TodoResult]:
    """Newest paired, size-bounded to-do result in ``history``."""
    for index in range(len(history) - 1, -1, -1):
        row = history[index]
        content = row.get("content")
        if row.get("role") != "tool" or not isinstance(content, str):
            continue
        call = _paired_todo_call(history, index)
        if call is None:
            continue
        if len(content) > MAX_TODO_RESULT_CHARS:
            logger.warning("Skipping oversized todo tool response in history: chars=%d", len(content))
            continue
        parsed = _parse_result(content)
        if parsed is not None:
            return TodoResult(index, call, *parsed)
    return None


def _insertion_slot(rows: List[Dict[str, Any]], after: int) -> int:
    """Where a call/result pair fits past row ``after`` without splitting a tool group or putting two
    assistant rows side by side: nearest before the last summary, else the first slot after it, else
    the end.

    Before the summary is preferred because that is where the pair belongs in time.
    """
    from agent.context_compressor import is_compaction_summary_message

    def fits(slot: int) -> bool:
        before, following = rows[slot - 1].get("role"), rows[slot].get("role")
        # Two user rows are merged by the replay repair; a pair between them would prevent that.
        return before in {"user", "tool"} and following != "tool" and (before, following) != ("user", "user")

    summary = max((i for i, row in enumerate(rows) if is_compaction_summary_message(row)), default=0)
    candidates = [*range(summary, 0, -1), *range(summary + 1, len(rows))]
    return next((slot for slot in candidates if slot > after and fits(slot)), len(rows))


def _bare_pair(source: List[Dict[str, Any]], found: TodoResult) -> List[Dict[str, Any]]:
    """The call and its result, without the rest of their turn. The arguments are emptied (a plain
    read of the list): the result already holds everything they did."""
    call = found.call
    if isinstance(call, dict):
        call = {**call, "function": {**call["function"], "arguments": "{}"}}
    else:
        call = {"id": coalesce_tool_call_id(call), "type": "function",
                "function": {"name": _call_name(call), "arguments": "{}"}}
    result = {
        key: value for key, value in source[found.index].items() if not key.startswith("_") and key != "api_content"
    }
    result["content"] = found.text
    return [
        {"role": "assistant", "content": "", "tool_calls": [call], TODO_CARRY_KEY: True},
        {**result, TODO_CARRY_KEY: True},
    ]


def carry_todo_result(source: List[Dict[str, Any]], rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Make ``rows``, a rewrite of ``source``, rebuild the same list as ``source`` (edits the list
    in place, never a row). Returns the rows it wrote; empty when the list was already intact.

    A shortened result gets its JSON back in its old position. When the call is gone, a bare
    call/result pair is inserted.
    """
    found = latest_todo_result(source)
    if found is None:
        return []
    kept = latest_todo_result(rows)
    if kept is not None and kept.text == found.text:
        return []
    call_id = source[found.index]["tool_call_id"]
    for index in range(len(rows) - 1, -1, -1):
        row = rows[index]
        if row.get("role") == "tool" and row.get("tool_call_id") == call_id and _paired_todo_call(rows, index) is not None:
            rows[index] = {**row, "content": found.text}
            return [rows[index]]
    slot = _insertion_slot(rows, after=kept.index if kept is not None else 0)
    rows[slot:slot] = _bare_pair(source, found)
    return rows[slot:slot + 2]
