"""Tests for the context-mode bridge plugin.

No Go toolchain and no build: the helper is replaced by monkeypatching
``_invoke`` (or ``_HELPER`` plus ``subprocess.run``) so the tests assert the
bridge's own contract — when it cuts, what it asks the helper to do, and that
every failure degrades to ``None`` / a plain message instead of an error.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from typing import List, Optional, Sequence

import pytest

_PLUGIN_DIR = Path(__file__).resolve().parents[1]
_MODULE_NAME = "context_mode_plugin_under_test"


@pytest.fixture(scope="module")
def plugin():
    spec = importlib.util.spec_from_file_location(_MODULE_NAME, _PLUGIN_DIR / "__init__.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[_MODULE_NAME] = module
    spec.loader.exec_module(module)
    return module


class _Helper:
    """Stand-in for ``gateway.gobuild.HelperBinary``."""

    def __init__(self, binary: Optional[str]) -> None:
        self.binary = binary

    def get(self) -> Optional[str]:
        return self.binary

    def peek(self) -> Optional[str]:
        return self.binary


class _Recorder:
    """Fake ``_invoke`` that records calls and replays one result."""

    def __init__(self, stdout: str = "", returncode: int = 0) -> None:
        self.stdout = stdout
        self.returncode = returncode
        self.calls: List[Sequence[str]] = []
        self.payloads: List[Optional[bytes]] = []

    def __call__(self, arguments, payload=None):
        self.calls.append(list(arguments))
        self.payloads.append(payload)
        return subprocess.CompletedProcess(
            args=list(arguments),
            returncode=self.returncode,
            stdout=self.stdout.encode("utf-8"),
            stderr=b"",
        )


@pytest.fixture
def recorder(plugin, monkeypatch):
    def _install(stdout: str = "", returncode: int = 0) -> _Recorder:
        rec = _Recorder(stdout, returncode)
        monkeypatch.setattr(plugin, "_invoke", rec)
        return rec

    return _install


def _big(prefix: str = "line of terminal output\n", repeat: int = 2000) -> str:
    return prefix * repeat


def _no_helper_runs(plugin, monkeypatch) -> None:
    """A helper spawn here means the bridge cut something it had to leave alone."""
    monkeypatch.setattr(plugin, "_HELPER", _Helper("ctxmode-helper"))
    monkeypatch.setattr(
        plugin.subprocess,
        "run",
        lambda *a, **kw: pytest.fail("helper must not be spawned"),
    )


def test_result_under_budget_is_untouched(plugin, monkeypatch):
    _no_helper_runs(plugin, monkeypatch)
    result = "short result\n"
    assert plugin._on_transform_tool_result(tool_name="terminal", args={"command": "ls"}, result=result) is None


def test_over_budget_result_returns_helper_stdout(plugin, recorder):
    rec = recorder("head\n⋯ ctx-mode: terminal result 30 KB → 8 KB, 10 of 20 lines cut · source s-abc123 ⋯\n")
    result = plugin._on_transform_tool_result(
        tool_name="terminal",
        args={"command": "make test"},
        result=_big(),
        session_id="session-1",
    )
    assert result is not None
    assert "source s-abc123" in result
    assert len(rec.calls) == 1
    arguments = rec.calls[0]
    assert arguments[0] == "cut"
    assert arguments[arguments.index("--tool") + 1] == "terminal"
    assert arguments[arguments.index("--intent") + 1] == "make test"
    assert arguments[arguments.index("--session") + 1] == "session-1"


def test_helper_exit_code_3_leaves_result_alone(plugin, recorder):
    rec = recorder("", returncode=3)
    assert plugin._on_transform_tool_result(tool_name="terminal", args={}, result=_big()) is None
    assert len(rec.calls) == 1


def test_missing_helper_leaves_result_alone(plugin, monkeypatch):
    monkeypatch.setattr(plugin, "_HELPER", _Helper(None))
    monkeypatch.setattr(
        plugin.subprocess,
        "run",
        lambda *a, **kw: pytest.fail("no binary, no spawn"),
    )
    assert plugin._on_transform_tool_result(tool_name="terminal", args={}, result=_big()) is None


def test_disable_env_skips_a_huge_result(plugin, monkeypatch):
    monkeypatch.setenv("CONTEXT_MODE_DISABLE", "1")
    _no_helper_runs(plugin, monkeypatch)
    assert plugin._on_transform_tool_result(tool_name="terminal", args={}, result=_big()) is None


def test_already_cut_result_is_not_cut_twice(plugin, monkeypatch):
    _no_helper_runs(plugin, monkeypatch)
    result = _big() + "\n⋯ ctx-mode: source s-abc123 holds the full result. ⋯"
    assert plugin._on_transform_tool_result(tool_name="terminal", args={}, result=result) is None


def test_json_error_payload_is_left_alone(plugin, monkeypatch):
    _no_helper_runs(plugin, monkeypatch)
    result = json.dumps({"error": "boom", "detail": "y" * 20000})
    assert plugin._on_transform_tool_result(tool_name="terminal", args={}, result=result) is None


def _real_terminal_result(output: str) -> str:
    """The exact key shape ``tools.terminal_tool_result.finalize_foreground_result`` emits."""
    return json.dumps(
        {
            "output": output,
            "exit_code": 0,
            "error": None,
            "output_total_chars": 53120,
            "full_output_path": "/home/luk/.hermes/cache/terminal-output/out-real.log",
            "truncation_note": (
                "Output exceeded the capture window (head+tail shown). "
                "Full output (53,120 chars) saved to /home/luk/.hermes/cache/terminal-output/out-real.log"
            ),
        },
        ensure_ascii=False,
    )


def test_json_terminal_result_cuts_only_output_and_keeps_every_other_key(plugin, recorder):
    """A real terminal result carries ``error: null``; that is not an error.

    Cutting it must rewrite the ``output`` field alone: exit code, spill
    metadata and truncation note survive with their original values, so the
    model can still read the full output through ``full_output_path``.
    """
    rec = recorder("head\n⋯ ctx-mode: terminal result 53 KB → 8 KB, 10 of 20 lines cut · source s-abc123 ⋯\n")
    payload = json.loads(_real_terminal_result(_big()))

    trimmed = plugin._on_transform_tool_result(
        tool_name="terminal",
        args={"command": "make test"},
        result=_real_terminal_result(_big()),
        session_id="session-1",
    )

    assert trimmed is not None
    assert len(rec.calls) == 1
    assert rec.payloads[0] is not None
    # The helper cut the output field, not the JSON wrapper around it.
    assert rec.payloads[0].decode("utf-8") == payload["output"]
    assert rec.calls[0][rec.calls[0].index("--intent") + 1] == "make test"

    trimmed_payload = json.loads(trimmed)
    assert trimmed_payload["output"] == rec.stdout
    assert list(trimmed_payload) == list(payload)
    assert {k: v for k, v in trimmed_payload.items() if k != "output"} == {
        k: v for k, v in payload.items() if k != "output"
    }
    assert len(trimmed) < len(_real_terminal_result(_big()))


def _truncated_terminal_window() -> str:
    """Terminal's head+tail window: the collector already dropped the middle.

    Mirrors the live payload — 182,983 chars produced, a 49,934-char window
    handed over with the omitted count named between the halves.
    """
    head = _big("line of early output\n", 900)
    tail = _big("line of late output\n", 900)
    marker = "\n\n... [OUTPUT TRUNCATED - 133,058 chars omitted out of 182,983 total] ...\n\n"
    return _real_terminal_result(head + marker + tail)


def test_truncated_terminal_window_is_never_stored_as_the_full_result(plugin, monkeypatch):
    """A window terminal already cut must not be stored as if it were whole.

    Cutting this payload dropped the marker's neighbourhood — where the only
    FATAL line sat — and claimed the remainder was the full result, while the
    spill file named by ``full_output_path`` still held it. The hook leaves the
    payload alone: the spill mechanism captured more than the helper could.
    """
    _no_helper_runs(plugin, monkeypatch)
    result = _truncated_terminal_window()
    payload = json.loads(result)

    assert payload["full_output_path"]
    assert "... [OUTPUT TRUNCATED - " in payload["output"]
    assert len(result) > plugin._budget()
    assert (
        plugin._on_transform_tool_result(
            tool_name="terminal", args={"command": "make test"}, result=result
        )
        is None
    )


def test_json_read_file_result_cuts_only_content(plugin, recorder):
    rec = recorder("line one\n⋯ ctx-mode: read_file result 40 KB → 9 KB, 3000 lines cut · source s-def456 ⋯\n")
    payload = {"content": _big("line\n", 4000), "total_lines": 4000, "truncated": True, "file_size": 40960}

    trimmed = plugin._on_transform_tool_result(
        tool_name="read_file", args={"path": "/var/log/app.log"}, result=json.dumps(payload)
    )

    assert trimmed is not None
    assert rec.payloads[0] is not None
    assert rec.payloads[0].decode("utf-8") == payload["content"]
    trimmed_payload = json.loads(trimmed)
    assert trimmed_payload["content"] == rec.stdout
    assert {k: v for k, v in trimmed_payload.items() if k != "content"} == {
        k: v for k, v in payload.items() if k != "content"
    }


def test_json_field_cut_failure_leaves_the_payload_alone(plugin, recorder):
    """One helper call; a failed cut must not fall back to cutting the wrapper."""
    rec = recorder("", returncode=3)
    assert (
        plugin._on_transform_tool_result(
            tool_name="terminal", args={}, result=_real_terminal_result(_big())
        )
        is None
    )
    assert len(rec.calls) == 1


def test_intent_names_what_the_call_looked_for(plugin):
    assert plugin._intent("terminal", {"command": "git log --oneline"}) == "git log --oneline"
    assert plugin._intent("read_file", {"path": "/var/log/app.log"}) == "/var/log/app.log"
    assert plugin._intent("search_files", {"pattern": "TODO", "path": "src"}) == "TODO src"
    assert plugin._intent("web_search", {"query": "go context"}) == "go context"
    assert plugin._intent("mystery_tool", {}) == "mystery_tool"


def test_session_prefers_session_id(plugin):
    assert plugin._session({"session_id": "sid", "task_id": "tid"}) == "sid"
    assert plugin._session({"task_id": "tid"}) == "tid"
    assert plugin._session({}) == "shared"
    assert plugin._session({"session_id": "  ", "task_id": ""}) == "shared"


def test_ctx_search_passes_queries_and_optional_source(plugin, recorder):
    rec = recorder("[s-abc123 terminal lines 10-20] timeout in build\n")
    reply = plugin._handle_ctx_search(
        {"queries": ["timeout", "build"], "limit": 3}, session_id="session-1"
    )
    assert reply == "[s-abc123 terminal lines 10-20] timeout in build"
    arguments = rec.calls[0]
    assert arguments[0] == "search"
    assert arguments[arguments.index("--query") + 1] == "timeout,build"
    assert arguments[arguments.index("--limit") + 1] == "3"
    assert arguments[arguments.index("--session") + 1] == "session-1"
    assert "--source" not in arguments

    rec = recorder("no matches\n")
    plugin._handle_ctx_search(
        {"queries": ["timeout"], "source": "s-abc123"}, task_id="task-1"
    )
    arguments = rec.calls[0]
    assert arguments[arguments.index("--source") + 1] == "s-abc123"
    assert arguments[arguments.index("--session") + 1] == "task-1"


def test_ctx_search_empty_stdout_says_no_matches(plugin, recorder):
    recorder("")
    assert plugin._handle_ctx_search({"queries": ["timeout"]}) == "no matches"
    assert plugin._handle_ctx_search({"queries": []}) == "ctx-mode: give ctx_search at least one query"


def test_ctx_stats_reports_the_stats_line(plugin, recorder):
    recorder("ctx-mode: 2 sources, 40 KB stored, 8 KB in context\n")
    assert plugin._handle_ctx_stats() == "ctx-mode: 2 sources, 40 KB stored, 8 KB in context"


def test_ctx_stats_without_helper(plugin, monkeypatch):
    monkeypatch.setattr(plugin, "_HELPER", _Helper(None))
    monkeypatch.setattr(
        plugin.subprocess,
        "run",
        lambda *a, **kw: pytest.fail("no binary, no spawn"),
    )
    assert plugin._handle_ctx_stats() == "ctx-mode: no stored results"
