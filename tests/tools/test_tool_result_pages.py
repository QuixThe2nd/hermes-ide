"""Oversized tool results page natively: following each marker's own ``read_file`` call
reaches every character exactly once. ``internal/spillbudget/testdata/pages.json`` is shared
with the Go twin; everything else runs the real handler against a temporary HERMES_HOME."""

import json
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from tools.budget_config import BudgetConfig, budget_for_context_window
from tools.file_tools import _get_file_ops, _handle_read_file
from tools.file_tools_read_tracking import _has_full_write_baseline
from tools.environments.base import BaseEnvironment
from tools.tool_result_storage import (
    _write_to_sandbox, enforce_turn_budget, extract_persisted_path, maybe_persist_tool_result)

TABLE = json.loads((Path(__file__).parents[2] / "internal/spillbudget/testdata/pages.json").read_text("utf-8"))
PAGE, PREVIEW = 3000, 500
SECRET = "ghp_" + "A1b2C3d4E5" * 4


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text(
        f"tool_budget:\n  result_size_chars: {PAGE}\n  preview_chars: {PREVIEW}\n")
    monkeypatch.setenv("HERMES_HOME", str(home))


def _read(path, task_id, **args):
    return json.loads(_handle_read_file({"path": str(path), **args}, task_id=task_id))


def _save(content, call_id, tool_name="terminal"):
    return maybe_persist_tool_result(content, tool_name, call_id, config=budget_for_context_window(None))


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


@pytest.mark.parametrize("args, fragment", [
    ({"char_offset": 12}, "past the end"),
    ({"char_offset": 0}, "char_offset"),
    ({"char_offset": "soon"}, "char_offset"),
])
def test_bad_offsets_are_named(tmp_path, args, fragment):
    (tmp_path / "f.txt").write_text("eleven char")
    result = _read(tmp_path / "f.txt", "bad", **args)
    assert fragment in result["error"] and "content" not in result


def test_guards_still_apply(tmp_path):
    (tmp_path / "blob").write_bytes(b"\x7fELF\x00\x01\x02" * 50)
    (tmp_path / "pic.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    assert "error" in _read(tmp_path / "blob", "guards", char_offset=1)
    assert "error" in _read(tmp_path / "pic.png", "guards", char_offset=1)
    assert "error" in _read("/dev/zero", "guards", char_offset=1)
    assert "error" in _read(tmp_path / "home" / "auth.json", "guards", char_offset=1)
    assert _read(tmp_path / "gone.txt", "guards", char_offset=1)["error"].startswith("File not found:")


def test_repeat_reads_dedupe_per_page(tmp_path):
    target = tmp_path / "f.txt"
    target.write_text("y" * (3 * PAGE))
    first, second = (_read(target, "dedup", char_offset=o) for o in (1, PAGE + 1))
    assert "content" in first and "content" in second and "content" in _read(target, "dedup")
    assert _read(target, "dedup", char_offset=1)["status"] == "unchanged"
    target.write_text("z" * 10)
    assert _read(target, "dedup", char_offset=1)["content"].startswith("z")


@pytest.mark.parametrize("lead", [PAGE - 1, PAGE - 20, PAGE - len(SECRET), PAGE - len(SECRET) - 1])
def test_secret_across_a_page_boundary_never_leaks(tmp_path, lead):
    target = tmp_path / "log.txt"
    target.write_text("w" * (lead - 1) + " " + SECRET + " tail text that follows the secret" * 9)
    pages = _walk(_read(target, "secret", char_offset=1)["content"], "secret")
    assert not re.search(r"A1b2|C3d4E5", "".join(pages))
    assert "«redacted:ghp_…»" in pages[0] + pages[1]
    assert pages[1].endswith("tail text that follows the secret")


def test_read_without_char_offset_is_line_numbered(tmp_path):
    (tmp_path / "f.txt").write_text("one\ntwo\n")
    assert _read(tmp_path / "f.txt", "plain") == _read(tmp_path / "f.txt", "plain2", offset=1)
    assert _read(tmp_path / "f.txt", "plain3")["content"].startswith("1|one\n2|two")


def test_paged_results_are_not_saved_again():
    """The turn budget may be exceeded by pages alone; re-saving one would nest markers."""
    paged = _save("p" * 9000, "first")
    page_two = json.dumps({"content": _walk(paged, "budget")[1]})
    read = _handle_read_file({"path": extract_persisted_path(paged), "char_offset": 1}, task_id="budget2")
    legacy = next(c["content"] for c in TABLE["saved_results"] if c["name"] == "legacy_block")
    messages = [{"tool_call_id": f"t{i}", "content": c} for i, c in enumerate([paged, legacy, read, page_two])]
    enforce_turn_budget(messages, config=BudgetConfig(turn_budget=100, preview_size=PREVIEW))
    assert [m["content"] for m in messages[:3]] == [paged, legacy, read]
    assert messages[3]["content"] != page_two  # no marker of its own: ordinary output


def test_result_that_fits_the_preview_advertises_no_page():
    assert maybe_persist_tool_result("short", "terminal", "t", threshold=0) == "short"


@pytest.mark.parametrize("case", TABLE["saved_results"], ids=lambda c: c["name"])
def test_extract_persisted_path_shared_table(case):
    assert (extract_persisted_path(case["content"]) or "") == case["path"]


def test_sandbox_copy_is_byte_exact_when_stdin_is_a_heredoc(tmp_path):
    """Heredoc backends append a newline, which would make the marker's total wrong."""
    def execute(cmd, stdin_data=None, **_):
        cmd = cmd if stdin_data is None else BaseEnvironment._embed_stdin_heredoc(cmd, stdin_data)
        done = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True)
        return {"output": done.stdout, "returncode": done.returncode}

    target = tmp_path / "hermes-results" / "x.txt"
    assert _write_to_sandbox("é one\n\ntwo", str(target), SimpleNamespace(execute=execute))
    assert target.read_bytes() == "é one\n\ntwo".encode()


def test_contract_matches_the_go_twin():
    from tools.tool_result_pages import is_page_read, page_marker, parse_page_marker, redacted_page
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
    for c in TABLE["redacted_pages"]:
        assert redacted_page(c["raw"], c["redacted"], c["start"], c["end"]) == c["page"], c["name"]
