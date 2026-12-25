"""Oversized tool results page natively: following each marker's own ``read_file`` call
reaches every character exactly once. ``internal/spillbudget/testdata/pages.json`` is shared
with the Go twin; everything else runs the real handler against a temporary HERMES_HOME."""

import base64
import json
import os
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent.redact import redact_sensitive_text
from tests.agent.test_tool_call_incremental_persistence import _make_agent, _mock_tool_call
from tools.budget_config import BudgetConfig, budget_for_context_window
from tools.file_tools import _get_file_ops, _handle_read_file
from tools.file_tools_char_pages import read_char_page
from tools.file_tools_read_tracking import _has_full_write_baseline
from tools.environments.base import BaseEnvironment
from tools.tool_result_pages import parse_page_marker
from tools.tool_result_storage import (
    _write_to_sandbox, enforce_turn_budget, extract_persisted_path, maybe_persist_tool_result)

TABLE = json.loads((Path(__file__).parents[2] / "internal/spillbudget/testdata/pages.json").read_text("utf-8"))
PAGE, PREVIEW = 3000, 500
SECRET = "ghp_" + "A1b2C3d4E5" * 4
KEY_BLOCK = "\n".join(["-----BEGIN PRIVATE KEY-----", *(f"FAKEkey{i:05d}" + "Zz09" * 13 for i in range(1200)),
                       "-----END PRIVATE KEY-----"])
SENSITIVE = {
    "key_block": "log start\n" + KEY_BLOCK + "\nlog goes on " * 600,
    "dense_phones": "".join(f"+1555{i:07d}\n" for i in range(900)),
    "length_changes_before_page_one_ends": f"key {SECRET} then " + "0123456789" * 900,
    **{f"secret_at_{lead}": "w" * (lead - 1) + f" {SECRET}" + " tail text that follows the secret" * 200
       for lead in (PREVIEW - 8, PAGE - 1, PAGE - 8, PAGE - 20, PAGE - len(SECRET), PAGE - len(SECRET) - 1)},
}


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text(
        f"tool_budget:\n  result_size_chars: {PAGE}\n  preview_chars: {PREVIEW}\n")
    monkeypatch.setenv("HERMES_HOME", str(home))


def _read(path, task_id, **args):
    return json.loads(_handle_read_file({"path": str(path), **args}, task_id=task_id))


def _save(content, call_id, tool_name="terminal", env=None):
    return maybe_persist_tool_result(content, tool_name, call_id, env, budget_for_context_window(None))


def _sandbox(tmp_path):
    """A heredoc backend that cannot see the host's saved results."""
    def execute(cmd, stdin_data=None, **_):
        cmd = cmd if stdin_data is None else BaseEnvironment._embed_stdin_heredoc(cmd, stdin_data)
        done = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True)
        return {"output": done.stdout, "returncode": 1 if cmd.startswith("test -r") else done.returncode}
    return SimpleNamespace(execute=execute, get_temp_dir=lambda: str(tmp_path))


def _walk(text, task_id):
    """Do what the model does: run the call each marker names until one says End."""
    pages = []
    while True:
        page, marker = text.rsplit("\n", 1)
        pages.append(page)
        call = re.search(r'read_file\(path=(".*"), char_offset=(\d+)\)\]$', marker)
        if call is None:
            assert marker.endswith("End.]"), marker
            return pages
        text = _read(json.loads(call[1]), task_id, char_offset=int(call[2]))["content"]


def _agent(context_length):
    agent = _make_agent()
    agent.context_compressor.context_length = context_length
    return agent


def _turn(agent, task_id, *reads):
    """Results of one model turn of ``read_file`` calls, through the real tool executor."""
    calls = [_mock_tool_call("read_file", json.dumps(args), f"call_{i}") for i, args in enumerate(reads)]
    messages = []
    agent._execute_tool_calls(SimpleNamespace(content="", tool_calls=calls), messages, task_id)
    return [message["content"] for message in messages]


def _shown(content):
    """Text of a page result and its ``(start, end, total, path)``, which must describe that text."""
    page, _, line = json.JSONDecoder().raw_decode(content)[0]["content"].rpartition("\n")
    marker = parse_page_marker(line)
    assert marker and len(page) == marker[1] - marker[0] + 1 and "[chars " not in page, line
    return page, marker


@pytest.mark.parametrize("content", [
    pytest.param(json.dumps({"output": "abc 123 " * 2000, "error": None}), id="one_json_line"),
    pytest.param("a line of output\n" * 900, id="multi_line"),
    pytest.param("\ufeffäöü€😀 row\r\n" * 900, id="unicode_bom_crlf"),
    pytest.param("x" * (PREVIEW + 2 * PAGE), id="exact_page_boundary"),
    pytest.param("control\x00\x01 output " * 500, id="control_characters"),
])
def test_following_the_markers_reaches_every_character_once(content, request):
    task_id = request.node.name
    saved = _save(content, "call")
    path = extract_persisted_path(saved)
    pages = _walk(saved, task_id)
    assert "".join(pages) == content
    # Later pages use the configured result size, not the preview.
    assert [len(p) for p in pages[1:-1]] == [PAGE] * (len(pages) - 2)
    assert path and not _has_full_write_baseline(path, task_id)


def test_remote_backend_pages_the_same_bytes(tmp_path, monkeypatch):
    """A non-local backend goes through the shell transport and must land on the same offsets."""
    target = tmp_path / "remote.txt"
    content = "\ufeffrow €😀\r\n" * 700
    target.write_bytes(content.encode())
    monkeypatch.setattr(type(_get_file_ops("remote")), "_native_read_enabled", lambda self: False)
    assert "".join(_walk(_read(target, "remote", char_offset=1)["content"], "remote")) == content


def test_remote_backend_pages_a_file_over_the_document_limit(tmp_path, monkeypatch):
    """The last page: a byte lost or a character split anywhere before it would move it."""
    content = "row €😀 of a long log\n" * 2_100_000
    (tmp_path / "large.log").write_bytes(content.encode())
    monkeypatch.setattr(type(_get_file_ops("large")), "_native_read_enabled", lambda self: False)
    start = len(content) - 999
    result = _read(tmp_path / "large.log", "large", char_offset=start)
    assert "error" not in result, result["error"]
    assert result["content"] == f"{content[-1000:]}\n[chars {start:,}-{len(content):,} of {len(content):,}. End.]"


def test_remote_backend_limit_names_the_way_out(tmp_path, monkeypatch):
    (tmp_path / "huge.log").touch()
    os.truncate(tmp_path / "huge.log", 1 << 30)  # sparse
    monkeypatch.setattr(type(_get_file_ops("huge")), "_native_read_enabled", lambda self: False)
    error = _read(tmp_path / "huge.log", "huge", char_offset=1)["error"]
    assert re.search(r"limit is [\d,]+\).* offset and limit ", error), error


@pytest.mark.parametrize("args, fragment", [
    ({"char_offset": 12}, "past the end"),
    ({"char_offset": 0}, "char_offset"),
    ({"char_offset": "soon"}, "char_offset"),
])
def test_bad_offsets_are_named(tmp_path, args, fragment):
    (tmp_path / "f.txt").write_text("eleven char")
    result = _read(tmp_path / "f.txt", "bad", **args)
    assert fragment in result["error"] and "content" not in result


@pytest.mark.parametrize("name, data", [
    ("a.docx", b"PK\x03\x04\x00"), ("a.XLSX", b"PK\x03\x04\x00"),
    ("binary.pdf", b"%PDF-1.4\n\x00\xff\xfe" * 50), ("ascii.pdf", b"%PDF-1.4\n1 0 obj\n" * 50),
])
def test_documents_say_to_read_without_char_offset(tmp_path, monkeypatch, name, data):
    monkeypatch.setattr("tools.read_extract._anydoc_module", SimpleNamespace())  # PDF converter installed
    (tmp_path / name).write_bytes(data)
    result = _read(tmp_path / name, "document", char_offset=1)
    assert "without char_offset" in result.get("error", ""), result


def test_notebooks_still_page_as_json(tmp_path):
    (tmp_path / "n.ipynb").write_text('{"cells": []}')
    assert _read(tmp_path / "n.ipynb", "notebook", char_offset=1)["content"].startswith('{"cells": []}\n[chars ')


def test_an_empty_file_reads_as_it_does_without_char_offset(tmp_path):
    (tmp_path / "empty.txt").touch()
    paged = _read(tmp_path / "empty.txt", "empty", char_offset=1)
    assert _has_full_write_baseline(str(tmp_path / "empty.txt"), "empty")
    assert "empty" in paged["hint"] and paged == _read(tmp_path / "empty.txt", "plain")


def test_guards_still_apply(tmp_path):
    (tmp_path / "blob").write_bytes(b"\x7fELF\x00\x01\x02" * 50)
    (tmp_path / "pic.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    assert "error" in _read(tmp_path / "blob", "guards", char_offset=1)
    assert "error" in _read(tmp_path / "pic.png", "guards", char_offset=1)
    assert "error" in _read("/dev/zero", "guards", char_offset=1)
    assert "error" in _read(tmp_path / "home" / "auth.json", "guards", char_offset=1)
    assert _read(tmp_path / "gone.txt", "guards", char_offset=1)["error"].startswith("File not found:")


@pytest.mark.parametrize("folder, readable", [("spillover", True), ("Downloads", False)])
def test_binary_check_knows_a_windows_saved_path(folder, readable, monkeypatch):
    ops, data = _get_file_ops("windows"), b"text with a \x00 in it"
    monkeypatch.setattr(ops, "_native_read_enabled", lambda: False)
    monkeypatch.setattr(ops, "read_file_bytes", lambda *_, **__: SimpleNamespace(
        error=None, base64_content=base64.b64encode(data).decode()))
    path = rf"C:\Users\p\hermes\cache\{folder}\a.txt"
    assert ("content" in read_char_page(ops, path, path, 1, PAGE)) is readable


def test_repeat_reads_dedupe_per_page(tmp_path):
    target = tmp_path / "f.txt"
    target.write_text("y" * (3 * PAGE))
    first, second = (_read(target, "dedup", char_offset=o) for o in (1, PAGE + 1))
    assert "content" in first and "content" in second and "content" in _read(target, "dedup")
    assert _read(target, "dedup", char_offset=1)["status"] == "unchanged"
    target.write_text("z" * 10)
    assert _read(target, "dedup", char_offset=1)["content"].startswith("z")


@pytest.mark.parametrize("enabled", [True, False], ids=["redacted", "redaction_off"])
@pytest.mark.parametrize("route", ["file", "saved", "sandbox"])
@pytest.mark.parametrize("name", SENSITIVE)
def test_pages_join_to_the_whole_redacted_text(name, route, enabled, tmp_path, monkeypatch, request):
    """Offsets count the redacted text, so no secret shows and no character is skipped or repeated."""
    monkeypatch.setattr("agent.redact._REDACT_ENABLED", enabled)
    content, target, task_id = SENSITIVE[name], tmp_path / "f.txt", request.node.name
    if route == "file":
        target.write_text(content)
        first = _read(target, task_id, char_offset=1)["content"]
    else:
        first = _save(content, "call", env=_sandbox(tmp_path) if route == "sandbox" else None)
        target = Path(extract_persisted_path(first))
        assert target.parent.name == ("hermes-results" if route == "sandbox" else "spillover")
    pages, view = _walk(first, task_id), redact_sensitive_text(content, file_read=True)
    if enabled:
        assert not re.search("FAKEkey|A1b2|C3d4E5", "".join(pages))
    assert "".join(pages) == view and (view != content) is enabled
    assert f" of {len(view):,}. " in first.rpartition("\n")[2]
    assert len(pages[0]) <= (PAGE if route == "file" else PREVIEW) and max(map(len, pages)) <= PAGE
    assert target.read_text() == content  # the file itself stays complete


def test_page_one_without_a_next_page_is_redacted_too(monkeypatch):
    """Redaction can shrink an oversized result below the preview, and a failed save still previews."""
    assert _save(KEY_BLOCK, "shrunk") == "[REDACTED PRIVATE KEY]"
    monkeypatch.setattr("tools.tool_result_storage._write_to_spillover", lambda *_: None)
    unsaved = _save(SENSITIVE["key_block"], "unsaved")
    assert "could not be saved" in unsaved and "FAKEkey" not in unsaved


def test_read_without_char_offset_is_line_numbered(tmp_path):
    (tmp_path / "f.txt").write_text("one\ntwo\n")
    assert _read(tmp_path / "f.txt", "plain") == _read(tmp_path / "f.txt", "plain2", offset=1)
    assert _read(tmp_path / "f.txt", "plain3")["content"].startswith("1|one\n2|two")


def test_paged_results_are_not_saved_again(tmp_path):
    """Re-saving a page would nest markers. A ``read_file`` page is shortened instead, and still names
    the next character when the turn has no room left."""
    paged = _save("p" * 9000, "first")
    page_two = json.dumps({"content": _walk(paged, "budget")[1]})
    path, whole = extract_persisted_path(paged), tmp_path / "whole.txt"
    whole.write_text("w" * 900)
    reads = [_handle_read_file({"path": str(p), "char_offset": 1}, task_id="budget2") for p in (path, whole)]
    legacy = next(c["content"] for c in TABLE["saved_results"] if c["name"] == "legacy_block")
    messages = [{"tool_call_id": f"t{i}", "content": c} for i, c in enumerate([paged, legacy, page_two, *reads])]
    enforce_turn_budget(messages, config=BudgetConfig(turn_budget=100, preview_size=PREVIEW))
    assert [m["content"] for m in messages[:2]] == [paged, legacy]
    assert messages[2]["content"] != page_two  # no marker of its own: ordinary output
    shown = [_shown(m["content"]) for m in messages[3:]]
    assert [marker for _, marker in shown] == [(1, 1, 9000, path), (1, 1, 900, str(whole))]
    assert [page[:2] for page, _ in shown] == ["p", "w"]


def test_page_size_follows_the_calling_sessions_context(tmp_path):
    (tmp_path / "home" / "config.yaml").unlink()
    (tmp_path / "f.txt").write_text("plain words " * 20_000)
    small, large = _agent(32_000), _agent(1_000_000)
    sizes = [len(_turn(agent, "contexts", {"path": str(tmp_path / "f.txt"), "char_offset": at})[0])
             for at, agent in enumerate([small, large, small], 1)]
    limit = budget_for_context_window(32_000).default_result_size
    assert max(sizes[0], sizes[2]) <= limit < 90_000 < sizes[1] <= 100_000


def test_parallel_pages_share_a_small_models_turn_budget(tmp_path):
    """Every turn stays inside the budget, and the markers still reach every character once, whether
    they start at a file or at page one of a saved result."""
    (tmp_path / "home" / "config.yaml").unlink()
    sources = {"prose": "plain words " * 6000, "escapes": '"\\\n\t€😀' * 6000, "short": "tail " * 3000, "tiny": "end"}
    for name, text in sources.items():
        (tmp_path / name).write_text(text)
    budget, agent = budget_for_context_window(32_000), _agent(32_000)
    pending, walked = {name: (str(tmp_path / name), 1) for name in sources}, dict.fromkeys(sources, "")
    sources["saved"] = "a line of output\n" * 4000
    first = maybe_persist_tool_result(sources["saved"], "terminal", "call", None, budget)
    walked["saved"], _, line = first.rpartition("\n")
    _, end, _, saved_path = parse_page_marker(line)
    pending["saved"] = (saved_path, end + 1)
    while pending:
        results = _turn(agent, "walk", *({"path": path, "char_offset": at} for path, at in pending.values()))
        assert max(map(len, results)) <= budget.default_result_size and sum(map(len, results)) <= budget.turn_budget
        for name, content in zip(list(pending), results):
            page, (start, end, total, path) = _shown(content)
            assert start == pending[name][1]
            walked[name] += page
            pending[name] = (path, end + 1)
            if end == total:
                del pending[name]
    assert all(walked[name] == text for name, text in sources.items())
    assert os.listdir(tmp_path / "home" / "cache" / "spillover") == [Path(saved_path).name]  # no page saved again


def test_result_that_fits_the_preview_advertises_no_page():
    assert maybe_persist_tool_result("short", "terminal", "t", threshold=0) == "short"


@pytest.mark.parametrize("case", TABLE["saved_results"], ids=lambda c: c["name"])
def test_extract_persisted_path_shared_table(case):
    assert (extract_persisted_path(case["content"]) or "") == case["path"]


def test_sandbox_copy_is_byte_exact_when_stdin_is_a_heredoc(tmp_path):
    """Heredoc backends append a newline, which would make the marker's total wrong."""
    target = tmp_path / "hermes-results" / "x.txt"
    assert _write_to_sandbox("é one\n\ntwo", str(target), _sandbox(tmp_path))
    assert target.read_bytes() == "é one\n\ntwo".encode()


@pytest.mark.parametrize("case", TABLE["file_pages"], ids=lambda c: c["name"])
def test_file_pages_shared_table(case, tmp_path, monkeypatch, request):
    monkeypatch.setattr("tools.file_tools_char_pages._configured_result_size", lambda: case["max_chars"])
    target = tmp_path / "x.txt"
    target.write_bytes(case["raw"].encode())
    texts = [_read(target, request.node.name, char_offset=1 + i * case["max_chars"])["content"]
             for i in range(len(case["pages"]))]
    assert [text.replace(str(target), "/h/x.txt") for text in texts] == case["pages"]


def test_contract_matches_the_go_twin():
    from tools.tool_result_pages import fit_page, fit_turn, is_page_read, page_marker, parse_page_marker
    from tools.tool_result_storage import generate_preview

    for c in TABLE["markers"]:
        assert page_marker(c["start"], c["end"], c["total"], c["path"]) == c["line"], c["name"]
        assert parse_page_marker(c["line"]) == (c["start"], c["end"], c["total"], c["path"]), c["name"]
    for c in TABLE["not_markers"]:
        assert parse_page_marker(c["line"]) is None, c["name"]
    for c in TABLE["first_pages"]:
        assert generate_preview(c["content"], c["max_chars"]) == (c["page"], c["has_more"]), c["name"]
    for c in TABLE["page_reads"]:
        assert is_page_read(c["content"]) is c["paged"], c["name"]
    for c in TABLE["fit_pages"]:
        assert fit_page(c["content"], c["max_chars"]) == c["fitted"], c["name"]
    for c in TABLE["fit_turns"]:
        assert fit_turn(c["results"], c["max_chars"]) == c["fitted"], c["name"]
