"""One session with an unavailable trim original must not block, or slip into, an export of the others."""

import json
import sys
from datetime import datetime
from types import SimpleNamespace

import pytest

from hermes_state import SessionDB
from hermes_state_trim import TrimTarget

_TEXT = "the exact tool output"


def _add(db, sid):
    db.create_session(sid, "cli")
    db.append_messages_batch(sid, [
        {"role": "user", "content": f"question of {sid}"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "call", "type": "function", "function": {"name": "terminal", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "call", "tool_name": "terminal", "content": f"{_TEXT} of {sid}"},
        {"role": "assistant", "content": "done"},
    ])
    row_id = next(m["id"] for m in db.get_messages(sid) if m["role"] == "tool")
    assert db.try_acquire_compression_lock(sid, "trimmer")
    db.trim_tool_results(sid, [TrimTarget(row_id, f"{_TEXT} of {sid}", lambda original: (
        f"[SHORTENED] Recover with session_search(session_id='{sid}', around_message_id={-original}, window=1)"))],
        lock_holder="trimmer")
    db.release_compression_lock(sid, "trimmer")
    db.end_session(sid, "done")


@pytest.fixture
def damaged(_isolate_hermes_home):
    """A trimmed session that lost its original, between two that kept theirs."""
    db = SessionDB()
    for sid in ("first", "damaged", "last"):
        _add(db, sid)
    db._execute_write(lambda conn: conn.execute(
        "DELETE FROM messages WHERE session_id = 'damaged' AND compacted = 2"))
    yield db
    db.close()


def _assert_only_the_whole_sessions(text):
    assert f"{_TEXT} of first" in text and f"{_TEXT} of last" in text
    assert "SHORTENED" not in text and "question of damaged" not in text


def test_export_all_returns_the_other_sessions_and_names_the_damaged_one(damaged, caplog):
    _assert_only_the_whole_sessions(json.dumps(damaged.export_all()))
    left_out = []
    exported = damaged.export_all(unavailable=left_out)
    assert left_out == ["damaged"] and "damaged" in caplog.text
    assert {session["id"]: session["messages"] for session in exported} == {
        sid: damaged.export_session(sid)["messages"] for sid in ("first", "last")}
    _assert_only_the_whole_sessions(json.dumps(exported))
    with pytest.raises(ValueError, match="damaged"):
        damaged.export_session("damaged")


@pytest.mark.parametrize("options", [
    ["--format", "jsonl"], ["--format", "jsonl", "--source", "cli"], ["--format", "html"],
    ["--format", "md", "--source", "cli"], ["--format", "md", "--source", "cli", "--lineage", "logical"],
    ["--format", "trace", "--source", "cli"],
], ids=" ".join)
def test_the_export_command_reports_the_damaged_session_and_writes_the_rest(
        damaged, options, tmp_path, monkeypatch, capsys):
    import hermes_cli.main as main_mod

    target = tmp_path / "out"
    if options[1] in ("jsonl", "html"):
        target = target.with_suffix("." + options[1])
    monkeypatch.setattr(sys, "argv", ["hermes", "sessions", "export", *options, str(target)])
    main_mod.main()
    out, err = capsys.readouterr()
    assert "Exported 2 session" in out
    assert "damaged" in err and "unavailable" in err and "first" not in err and "last" not in err
    files = [target] if target.is_file() else [path for path in target.iterdir() if path.name != "manifest.jsonl"]
    _assert_only_the_whole_sessions("".join(path.read_text(encoding="utf-8") for path in files))


@pytest.mark.parametrize("output_format", ["jsonl", "html", "md", "trace"])
def test_exporting_the_damaged_session_writes_nothing_and_says_why(
        damaged, output_format, tmp_path, monkeypatch, capsys):
    import hermes_cli.main as main_mod

    target = tmp_path / f"out.{output_format}"
    monkeypatch.setattr(sys, "argv", [
        "hermes", "sessions", "export", "--format", output_format, "--session-id", "damaged", str(target)])
    main_mod.main()
    out, err = capsys.readouterr()
    assert "Exported" not in out and "'damaged' cannot be copied" in err
    assert not target.is_file() and not (target.is_dir() and list(target.iterdir()))


def test_the_console_export_reports_the_damaged_session_and_writes_the_rest(damaged, tmp_path):
    from hermes_cli.console_engine import HermesConsoleEngine

    target = tmp_path / "out.jsonl"
    result = HermesConsoleEngine().execute(f"sessions export {target}", confirmed=True)
    assert result.status == "ok" and "Exported 2 session" in result.output and "'damaged'" in result.output
    _assert_only_the_whole_sessions(target.read_text(encoding="utf-8"))
    single = HermesConsoleEngine().execute(f"sessions export {target} --session-id damaged", confirmed=True)
    assert single.status == "error" and "'damaged' cannot be copied" in single.output


def test_save_never_writes_the_shortened_text(damaged, tmp_path, capsys):
    from hermes_cli.cli_session_mixin import CLISessionMixin

    history = damaged.get_messages_as_conversation("damaged")
    assert "SHORTENED" in json.dumps(history)
    cli = SimpleNamespace(_session_db=damaged, session_id="damaged", conversation_history=history,
                          model="m", session_start=datetime.now())
    target = tmp_path / "saved.json"
    CLISessionMixin.save_conversation(cli, f"/save json {target}")
    assert "cannot be copied" in capsys.readouterr().out and not target.exists()
