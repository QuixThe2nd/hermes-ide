"""context-mode: keep oversized tool results out of the model's context.

Why: one verbose ``terminal`` dump or a large ``read_file`` can consume a big
share of the context window in a single turn, which pushes the conversation
toward compression and invalidates the prompt cache for every later turn. When
a result exceeds a byte budget this plugin stores the full text under the
profile's plugin data directory, returns a cut-down version (head, the middle
blocks that best match the tool call's intent, tail, and a marker naming the
source), and registers ``ctx_search`` so the model can pull the omitted lines
back on demand. A JSON result whose bulk lives in one text field (terminal's
``output``, read_file's ``content``) is cut inside that field only, so exit
codes, spill paths and other machine keys reach the model unchanged.

This is a native port of the idea in github.com/mksglu/context-mode
(Elastic-2.0): no npm package, no MCP server, no sandbox, no third-party
dependencies. The cutting and storing live in the repo's Go helper
(``internal/ctxmode``) so the Python side stays a thin bridge.

Fail-open is the contract: every failure (disabled helper, missing Go
toolchain, store I/O, bad JSON, timeout) returns ``None`` from the hook, which
leaves the original tool result untouched. The plugin never replaces a result
with an error string.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from gateway.gobuild import HelperBinary
from plugins.plugin_storage import plugin_data_dir

logger = logging.getLogger(__name__)

DEFAULT_BUDGET = 16384
_HELPER_TIMEOUT_SECONDS = 30
_SKIP_TOOLS = {"ctx_search", "ctx_stats"}
_TRUTHY = {"1", "true", "yes", "on"}
_CUT_MARKER = "ctx-mode: source "
# Fields that hold a tool's bulk text; a JSON result with one over budget is
# cut field-by-field so its machine keys survive.
_JSON_TEXT_FIELDS = ("output", "content")
# Terminal's bounded collector hands the hook a head+tail window, never the
# full stream, and splices this notice line between the halves
# (tools/tool_output_truncate.py::truncation_notice, tools/terminal_tool.py).
_TRUNCATION_MARKER = "[OUTPUT TRUNCATED - "

_HELPER = HelperBinary(
    module="ctxmode",
    sources=("ctxmode.go", "store.go"),
    build_target="./cmd/ctxmode",
    cache_dir="ctxmode",
    binary_stem="ctxmode",
    label="ctx-mode helper",
    failure_hint="context-mode stays passive until the Go helper builds (needs the Go toolchain)",
)

CTX_SEARCH_SCHEMA: Dict[str, Any] = {
    "name": "ctx_search",
    "description": (
        "Search the full text of tool results that context-mode cut down. "
        "Use this when a cut tool result says a source holds the full output: "
        "pass up to 6 short queries (identifiers, error words, paths) and the "
        "source id from the marker. Omit source to search every cut result of "
        "this session. Returns one line per matching block with its line range."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "queries": {
                "type": "array",
                "items": {"type": "string"},
                "minItems": 1,
                "maxItems": 6,
                "description": "Search terms; each entry is one query.",
            },
            "source": {
                "type": "string",
                "description": "Source id from the cut marker (for example s-1a2b3c).",
            },
            "limit": {
                "type": "integer",
                "description": "Maximum hits to return (default 8).",
                "default": 8,
            },
        },
        "required": ["queries"],
    },
}

CTX_STATS_SCHEMA: Dict[str, Any] = {
    "name": "ctx_stats",
    "description": (
        "Report how many tool results context-mode stored for this session, "
        "how much full text they hold, and how many bytes were handed to the "
        "model instead. No parameters."
    ),
    "parameters": {"type": "object", "properties": {}},
}


def _truthy_env(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in _TRUTHY


def _budget() -> int:
    """Cut budget in bytes; CONTEXT_MODE_BUDGET overrides the default."""
    raw = os.environ.get("CONTEXT_MODE_BUDGET", "").strip()
    if not raw:
        return DEFAULT_BUDGET
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_BUDGET
    return value if value > 0 else DEFAULT_BUDGET


def _store_dir() -> Path:
    return plugin_data_dir("context-mode") / "store"


def _session(kwargs: Dict[str, Any]) -> str:
    """Session key: hook kwargs session_id, then task_id, else shared."""
    for key in ("session_id", "task_id"):
        value = kwargs.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return "shared"


def _stringify(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (list, tuple)):
        parts = [str(item).strip() for item in value if isinstance(item, (str, int, float))]
        return " ".join(part for part in parts if part)
    return ""


def _intent(tool_name: str, args: Any) -> str:
    """A compact description of what the call was looking for.

    Only the fields a reader would type into a search box: terminal's command,
    read_file's path, search_files' pattern/path, web_*'s query or URL. Anything
    else falls back to the tool name so the cut still names a purpose.
    """
    params = args if isinstance(args, dict) else {}
    if tool_name == "terminal":
        parts = [_stringify(params.get("command"))]
    elif tool_name == "read_file":
        parts = [_stringify(params.get("path"))]
    elif tool_name == "search_files":
        parts = [_stringify(params.get("pattern")), _stringify(params.get("path"))]
    elif tool_name.startswith("web_"):
        parts = [
            _stringify(params.get("query")),
            _stringify(params.get("url")),
            _stringify(params.get("urls")),
        ]
    else:
        parts = [tool_name]
    intent = " ".join(part for part in parts if part).strip()
    return (intent or tool_name or "tool")[:300]


def _is_error_payload(parsed: Dict[str, Any]) -> bool:
    """A JSON tool error is already short and must keep its exact shape.

    The ``error`` key alone does not mean an error: every successful terminal
    result carries ``"error": null``. Keying on presence skipped every real
    terminal result; only a truthy error value marks one.
    """
    return bool(parsed.get("error"))


def _json_object(result: str) -> Optional[Dict[str, Any]]:
    """Parse a JSON object tool result, or ``None`` when it is not one."""
    if not result.lstrip().startswith("{"):
        return None
    try:
        parsed = json.loads(result)
    except (ValueError, TypeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _byte_len(text: str) -> int:
    return len(text.encode("utf-8", errors="replace"))


def _oversized_text_field(parsed: Dict[str, Any], budget: int) -> Optional[str]:
    """The result field that carries the bulk text, when it exceeds the budget.

    Terminal results keep their dump in ``output``, read_file in ``content``.
    Cutting the field instead of the serialized wrapper keeps the machine keys
    (exit code, spill path, truncation note) intact for the model.
    """
    for field in _JSON_TEXT_FIELDS:
        value = parsed.get(field)
        if isinstance(value, str) and _byte_len(value) > budget:
            return field
    return None


def _already_truncated_window(parsed: Dict[str, Any]) -> bool:
    """Whether this JSON result is a head+tail window the tool already cut.

    The signal is the truncation marker inside the text field, not
    ``full_output_path``: the spill handle only says a complete copy exists on
    disk, while it is the marker line that proves the middle is gone. A payload
    can carry ``full_output_path`` with a whole output (that is the middletail
    test fixture), and skipping it would lose the cut the plugin is there for.
    The live failure carried both: terminal's 49,934-char window (a 182,983-char
    stream, 133,058 omitted) was cut again and stored as if it were the full
    text, swallowing the marker's own neighbourhood — where the only FATAL line
    sat — while the spill file still held it. Cutting a window can only replace
    a complete capture with a partial one, so leave it alone and let the model
    read the spill file.
    """
    for field in _JSON_TEXT_FIELDS:
        value = parsed.get(field)
        if isinstance(value, str) and _TRUNCATION_MARKER in value:
            return True
    return False


def _invoke(arguments: Sequence[str], payload: Optional[bytes] = None) -> Optional[subprocess.CompletedProcess]:
    binary = _HELPER.get()
    if not binary:
        return None
    try:
        return subprocess.run(
            [binary, *arguments],
            input=payload,
            capture_output=True,
            timeout=_HELPER_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("context-mode helper failed: %s", exc)
        return None


def _cut_text(
    text: str, tool_name: str, args: Any, kwargs: Dict[str, Any], budget: int
) -> Optional[str]:
    """Run the helper on one text; ``None`` means "leave the original alone"."""
    process = _invoke(
        [
            "cut",
            "--store", str(_store_dir()),
            "--session", _session(kwargs),
            "--tool", tool_name or "tool",
            "--intent", _intent(tool_name, args),
            "--budget", str(budget),
        ],
        text.encode("utf-8", errors="replace"),
    )
    if process is None or process.returncode != 0:
        return None
    return process.stdout.decode("utf-8", errors="replace") or None


def _on_transform_tool_result(
    tool_name: str = "",
    args: Any = None,
    result: Any = None,
    **kwargs: Any,
) -> Optional[str]:
    """Cut one oversized tool result. ``None`` means "leave it untouched"."""
    if _truthy_env("CONTEXT_MODE_DISABLE"):
        return None
    if not isinstance(result, str) or not result:
        return None
    if tool_name in _SKIP_TOOLS:
        return None
    budget = _budget()
    if _byte_len(result) <= budget:
        return None
    if _CUT_MARKER in result:
        return None

    parsed = _json_object(result)
    if parsed is not None:
        if _is_error_payload(parsed):
            return None
        # A truncated window is already less than the spill file; storing its
        # cut would claim the window was the full result.
        if _already_truncated_window(parsed):
            return None
        field = _oversized_text_field(parsed, budget)
        if field is not None:
            cut = _cut_text(parsed[field], tool_name, args, kwargs, budget)
            if cut is None:
                return None
            # Preserve every other key and its value: the spill path and
            # truncation note must keep pointing at the full original.
            trimmed = dict(parsed)
            trimmed[field] = cut
            return json.dumps(trimmed, ensure_ascii=False)

    return _cut_text(result, tool_name, args, kwargs, budget)


def _coerce_queries(raw: Any) -> List[str]:
    if isinstance(raw, str):
        return [part.strip() for part in raw.split(",") if part.strip()]
    if isinstance(raw, (list, tuple)):
        return [str(item).strip() for item in raw if str(item).strip()]
    return []


def _handle_ctx_search(arguments: Any = None, **kwargs: Any) -> str:
    params = arguments if isinstance(arguments, dict) else {}
    queries = _coerce_queries(params.get("queries"))
    if not queries:
        return "ctx-mode: give ctx_search at least one query"
    source = params.get("source")
    source_arg = source.strip() if isinstance(source, str) else ""
    limit = params.get("limit")
    limit_arg = str(limit) if isinstance(limit, int) and not isinstance(limit, bool) and limit > 0 else "8"

    process = _invoke(
        [
            "search",
            "--store", str(_store_dir()),
            "--session", _session(kwargs),
            "--query", ",".join(queries),
            "--limit", limit_arg,
        ]
        + (["--source", source_arg] if source_arg else []),
    )
    if process is None or process.returncode != 0:
        return "ctx-mode: helper unavailable (the original tool result is unchanged)"
    text = process.stdout.decode("utf-8", errors="replace").strip()
    return text or "no matches"


def _handle_ctx_stats(arguments: Any = None, **kwargs: Any) -> str:
    process = _invoke(
        ["stats", "--store", str(_store_dir()), "--session", _session(kwargs)]
    )
    if process is None or process.returncode != 0:
        return "ctx-mode: no stored results"
    text = process.stdout.decode("utf-8", errors="replace").strip()
    return text or "ctx-mode: no stored results"


def _helper_available() -> bool:
    return bool(_HELPER.peek())


def register(ctx: Any) -> None:
    ctx.register_hook("transform_tool_result", _on_transform_tool_result)
    ctx.register_tool(
        name="ctx_search",
        toolset="context-mode",
        schema=CTX_SEARCH_SCHEMA,
        handler=_handle_ctx_search,
        check_fn=_helper_available,
        emoji="🪟",
    )
    ctx.register_tool(
        name="ctx_stats",
        toolset="context-mode",
        schema=CTX_STATS_SCHEMA,
        handler=_handle_ctx_stats,
        check_fn=_helper_available,
        emoji="🪟",
    )
