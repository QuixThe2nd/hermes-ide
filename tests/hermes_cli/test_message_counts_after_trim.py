"""A number of messages shown to the user leaves out the originals that a trim keeps.

The doctor, a backup import and a partial recovery each count the messages of a store on their own. The first two read
stores of older versions too, where no column tells an original from a message.
"""

from __future__ import annotations

import sqlite3
import zipfile
from argparse import Namespace
from pathlib import Path

import pytest

from hermes_cli.backup import run_import
from hermes_cli.backup_restore import _count_session_rows
from hermes_cli.session_recovery import recover_session_database
from hermes_cli.sessions_cmd import _print_recovery_verdict
from hermes_state import SessionDB
from hermes_state_dbfile import collect_state_db_stats
from tests.agent.test_cold_cache_trim import _HOUR, _noted, _seed, _trim

_CHAT = "20260812_135300_abc001"


def _copy(source: Path, target: Path) -> None:
    with sqlite3.connect(source) as conn, sqlite3.connect(target) as copy:
        conn.backup(copy)
    conn.close()
    copy.close()


def _chat(path: Path, *, trimmed: bool) -> int:
    """Store a chat at *path* and return how many messages it has."""
    with SessionDB(path) as db:
        env = (None, None, db, _CHAT)
        _seed(env, _HOUR)
        count = len(db.get_messages(_CHAT))
        if trimmed:
            assert _noted({"messages": _trim(env)}) == [0, 4]
        assert db.message_count() == count
    return count


@pytest.mark.parametrize("trimmed", [False, True], ids=["never trimmed", "trimmed"])
def test_the_doctor_and_the_import_count_the_messages_of_the_chat(tmp_path, trimmed):
    count = _chat(tmp_path / "state.db", trimmed=trimmed)
    assert collect_state_db_stats(tmp_path / "state.db")["messages"] == count
    assert _count_session_rows(tmp_path / "state.db") == (1, count)


@pytest.mark.parametrize("later_columns", ["", ", active INTEGER NOT NULL DEFAULT 1"], ids=["neither", "active only"])
def test_a_store_from_before_the_compacted_column_is_counted_whole(tmp_path, later_columns):
    with sqlite3.connect(tmp_path / "state.db") as conn:
        conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT)")
        conn.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, content TEXT"
                     f"{later_columns})")
        conn.executemany("INSERT INTO sessions VALUES (?, 'cli')", [("one",), ("two",)])
        conn.executemany("INSERT INTO messages (session_id, role, content) VALUES (?, 'user', 'hello')",
                         [("one",), ("one",), ("two",)])
    conn.close()
    assert collect_state_db_stats(tmp_path / "state.db")["messages"] == 3
    assert _count_session_rows(tmp_path / "state.db") == (2, 3)


@pytest.mark.parametrize("lost_messages", [0, 1], ids=["same chat", "shorter chat"])
def test_an_import_reports_lost_messages_and_not_lost_originals(tmp_path, monkeypatch, capsys, lost_messages):
    """The backup is from before the trim, so it holds the same chat with no original beside it."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    # An import ends by installing the gateway service of the machine it runs on.
    monkeypatch.setattr("hermes_cli.gateway.ensure_gateway_service", lambda **_kwargs: False)
    monkeypatch.setattr("hermes_cli.gateway._is_service_running", lambda: False)
    count = _chat(tmp_path / "backup.db", trimmed=False)
    _copy(tmp_path / "backup.db", home / "state.db")
    with SessionDB(home / "state.db") as db:
        assert _trim((None, None, db, _CHAT))
        for _ in range(lost_messages):
            db.append_message(_CHAT, "user", "one more question")
    with zipfile.ZipFile(tmp_path / "backup.zip", "w") as archive:
        archive.write(tmp_path / "backup.db", "state.db")

    run_import(Namespace(zipfile=str(tmp_path / "backup.zip"), force=True))
    out = capsys.readouterr().out
    assert ("Session data replaced by older backup contents" in out) == bool(lost_messages)
    if lost_messages:
        assert f"1 session(s) / {count + lost_messages} message(s) -> 1 / {count}" in out


@pytest.mark.parametrize("trimmed", [False, True], ids=["never trimmed", "trimmed"])
def test_a_partial_recovery_reports_the_messages_of_the_chat(tmp_path, capsys, trimmed):
    count = _chat(tmp_path / "state.db", trimmed=trimmed)
    with sqlite3.connect(tmp_path / "state.db") as conn:
        conn.execute("DELETE FROM sessions")
    conn.close()
    output = tmp_path / "recovered.db"
    report = recover_session_database(tmp_path / "state.db", output, work_dir=tmp_path, allow_partial=True)
    assert _print_recovery_verdict(report, output, True) == 0
    assert f"Recovered 1 sessions and {count} messages." in capsys.readouterr().out
    assert any(f"to retain {count} message(s)" in warning for warning in report["verification"]["warnings"])
