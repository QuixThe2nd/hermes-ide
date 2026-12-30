"""Page-level recovery keeps the message ids that must not open an unrelated row.

``trim_legacy_links`` blocks ids of notes whose original is gone, because an unrelated message may have that id now.
When the schema page is lost, ``.recover`` returns every record without its table name, so a link looks like any
other pair of a text and a number. The shell's output is rebuilt here from a real store, record by record; only the
shell itself is replaced, so these tests also run where no usable ``sqlite3`` is installed.
"""

from __future__ import annotations

import json
import sqlite3

import pytest

from hermes_cli import session_lost_and_found
from hermes_cli.session_recovery import recover_session_database
from hermes_state import SessionDB
from tools.session_search_tool import session_search

_CHAT, _OTHER, _BLOCKED = "20260812_135300_abc001", "20260812_135301_abc002", 9
_CHAT_KEY = "agent:main:discord:dm:1"
_TABLES = ("sessions", "messages", "trim_legacy_links", "sqlite_sequence", "gateway_hygiene_state")
_INDEXES = {"trim_legacy_links": "session_id, anchor, rowid", "messages": "session_id, id, id"}


def _recovered_records(healthy, lf_path, lost) -> None:
    """Write what ``.recover`` finds in the pages of *healthy*, without the b-trees named in *lost*."""
    source, found = sqlite3.connect(healthy), sqlite3.connect(lf_path)
    width = len(source.execute("PRAGMA table_info(sessions)").fetchall())
    found.execute("CREATE TABLE lost_and_found (rootpgno INTEGER, pgno INTEGER, nfield INTEGER, id INTEGER, "
                  f"{', '.join(f'c{n}' for n in range(width))})")

    def add(root, rowid, record):
        cells = [root, root, len(record), rowid, *record, *[None] * (width - len(record))]
        found.execute(f"INSERT INTO lost_and_found VALUES ({', '.join('?' * len(cells))})", cells)

    for number, table in enumerate(_TABLES):
        if table not in lost:
            # The row id of a message is its INTEGER PRIMARY KEY, so the record itself holds NULL in its place.
            columns = ["NULL" if (table, column[1]) == ("messages", "id") else f'"{column[1]}"'
                       for column in source.execute(f"PRAGMA table_info({table})")]
            for rowid, *record in source.execute(f"SELECT rowid, {', '.join(columns)} FROM {table}"):
                add(10 + number, rowid, record)
        if table in _INDEXES and f"{table} index" not in lost:
            for record in source.execute(f"SELECT {_INDEXES[table]} FROM {table}"):
                add(20 + number, None, record)
    found.commit()
    found.close()
    source.close()


@pytest.fixture()
def recover(tmp_path, monkeypatch):
    """``recover(links, sessions, lost)`` loses the schema page of a store and returns the recovered one."""
    opened = []

    def run(links, sessions=(_CHAT, _OTHER), lost=()):
        source, healthy, output = (tmp_path / name for name in ("state.db", "healthy.db", "recovered.db"))
        with SessionDB(source) as db:
            for sid in sessions:
                db.create_session(sid, "cli")
                for n in range(12):
                    db.append_message(sid, "user" if n % 2 == 0 else "assistant", f"message {n} of {sid}")
            db._execute_write(lambda conn: conn.executemany(
                "INSERT INTO trim_legacy_links (session_id, anchor) VALUES (?, ?)", links))
            db._execute_write(lambda conn: conn.execute(
                "INSERT INTO gateway_hygiene_state (session_key, failure_streak) VALUES (?, 3)", (_CHAT_KEY,)))
        with sqlite3.connect(source) as conn:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.close()
        intact = source.read_bytes()
        healthy.write_bytes(intact)
        # An impossible cell count in the b-tree header of page 1: no table can be found by its name any more.
        source.write_bytes(intact[:103] + b"\xff\xff" + intact[105:])

        def shell(_source, lf_path, _binary, **_kwargs):
            _recovered_records(healthy, lf_path, lost)
            return {"binary": "synthetic", "attempts": []}

        monkeypatch.setattr(session_lost_and_found, "find_sqlite3_cli", lambda: "synthetic")
        monkeypatch.setattr(session_lost_and_found, "run_cli_lost_and_found_recover", shell)
        report = recover_session_database(source, output, work_dir=tmp_path, allow_partial=True)
        assert report["mode"] == "lost_and_found_salvage" and not report["verification"]["errors"]
        opened.append(SessionDB(output))
        return opened[0], report

    yield run
    for db in opened:
        db.close()


def _opens(db, session_id, message_id) -> bool:
    found = json.loads(session_search(
        db=db, current_session_id="another", session_id=session_id, around_message_id=message_id, window=1))
    return any(m["id"] == message_id for m in found.get("messages", []))


def _ids(db, session_id) -> list:
    return [m["id"] for m in db.get_messages(session_id)]


@pytest.mark.parametrize("lost", [(), ("trim_legacy_links index",)], ids=["index found", "index lost"])
def test_a_blocked_id_stays_blocked(recover, lost):
    db, report = recover([(_CHAT, _BLOCKED)], lost=lost)
    ids = _ids(db, _CHAT)
    assert _BLOCKED in ids
    assert [i for i in ids if not _opens(db, _CHAT, i)] == [_BLOCKED]
    assert all(_opens(db, _OTHER, i) for i in _ids(db, _OTHER))
    assert report["lost_and_found"]["trim_links"] == {"restored": 1, "unmapped": 0}


@pytest.mark.parametrize("name", ["messages", _CHAT_KEY], ids=["a table's name", "a session key"])
def test_a_record_that_may_be_no_link_blocks_its_session(recover, name):
    """``sqlite_sequence`` and ``gateway_hygiene_state`` hold a text and a number, too. If a session has that name,
    nobody can tell which ids of it are safe."""
    db, report = recover([(_CHAT, _BLOCKED)], sessions=(_CHAT, name))
    assert not any(_opens(db, name, i) for i in _ids(db, name))
    assert [i for i in _ids(db, _CHAT) if not _opens(db, _CHAT, i)] == [_BLOCKED]
    assert report["lost_and_found"]["trim_links"] == {"restored": 1, "unmapped": 1}
    assert any("could not be restored" in warning for warning in report["verification"]["warnings"])


def test_records_of_other_tables_do_not_become_links(recover):
    db, report = recover([])
    assert all(_opens(db, sid, i) for sid in (_CHAT, _OTHER) for i in _ids(db, sid))
    assert report["lost_and_found"]["trim_links"] == {"restored": 0, "unmapped": 0}


def test_a_link_of_a_lost_session_is_counted(recover):
    db, report = recover([(_CHAT, _BLOCKED)], lost=("sessions", "messages", "messages index"))
    assert db.get_session(_CHAT) is None
    assert report["lost_and_found"]["trim_links"] == {"restored": 0, "unmapped": 1}
