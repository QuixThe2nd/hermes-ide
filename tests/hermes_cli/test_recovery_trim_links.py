"""After page-level recovery a trim note opens its own original or nothing.

When the schema page is lost, ``.recover`` returns every record without its table name. The shell's output is rebuilt
here from a real store, record by record; only the shell itself is replaced, so these tests also run where no usable
``sqlite3`` is installed.
"""

from __future__ import annotations

import json
import sqlite3

import pytest

from hermes_cli import session_lost_and_found
from hermes_cli.session_recovery import recover_session_database
from hermes_state import SessionDB
from tests.agent.test_cold_cache_trim import _HOUR, _NOTE, _RESULTS, _noted, _recover, _seed, _trim
from tests.hermes_cli.test_session_recovery import _btree_leaf_pages
from tools.session_search_tool import session_search

_CHAT, _OTHER = "20260812_135300_abc001", "20260812_135301_abc002"
_TABLES = ("sessions", "messages", "sqlite_sequence", "gateway_hygiene_state")


def _recovered_records(healthy, lf_path, lost) -> None:
    """Write what ``.recover`` finds in the pages of *healthy*, without the messages whose ids are in *lost*."""
    source, found = sqlite3.connect(healthy), sqlite3.connect(lf_path)
    width = len(source.execute("PRAGMA table_info(sessions)").fetchall())
    found.execute("CREATE TABLE lost_and_found (rootpgno INTEGER, pgno INTEGER, nfield INTEGER, id INTEGER, "
                  f"{', '.join(f'c{n}' for n in range(width))})")

    def add(root, rowid, record):
        cells = [root, root, len(record), rowid, *record, *[None] * (width - len(record))]
        found.execute(f"INSERT INTO lost_and_found VALUES ({', '.join('?' * len(cells))})", cells)

    for number, table in enumerate(_TABLES):
        # The row id of a message is its INTEGER PRIMARY KEY, so the record itself holds NULL in its place.
        columns = ["NULL" if (table, column[1]) == ("messages", "id") else f'"{column[1]}"'
                   for column in source.execute(f"PRAGMA table_info({table})")]
        for rowid, *record in source.execute(f"SELECT rowid, {', '.join(columns)} FROM {table}"):
            if table != "messages" or rowid not in lost:
                add(10 + number, rowid, record)
    for record in source.execute("SELECT session_id, id, id FROM messages"):
        add(20, None, record)
    found.commit()
    found.close()
    source.close()


@pytest.fixture()
def recover(tmp_path, monkeypatch):
    """``recover(change)`` loses the schema page of a store with a chat and returns the env of the recovered chat.
    ``change(env)`` may alter the chat before and returns the ids of the messages that are lost, too."""
    opened = []

    def run(change):
        source, healthy, output = (tmp_path / name for name in ("state.db", "healthy.db", "recovered.db"))
        with SessionDB(source) as db:
            db.create_session(_OTHER, "cli")
            for n in range(6):
                db.append_message(_OTHER, "user" if n % 2 == 0 else "assistant", f"message {n}")
            env = (None, None, db, _CHAT)
            _seed(env, _HOUR)
            lost = change(env)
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
        return None, None, opened[0], _CHAT

    yield run
    for db in opened:
        db.close()


def _notes(env) -> dict:
    return {m["tool_call_id"]: m for m in env[2].get_messages(env[3]) if _NOTE.search(str(m["content"]))}


def _original_id(note) -> int:
    return -int(_NOTE.search(note["content"])[2])


def _refused(found) -> bool:
    return isinstance(found, dict) and found["success"] is False and "trim original is unavailable" in found["error"]


def test_every_note_opens_its_own_original_after_the_schema_page_is_lost(recover):
    def change(env):
        assert _noted({"messages": _trim(env)}) == [0, 4]
        return ()

    env = recover(change)
    assert {call: _recover(env, note["content"]) for call, note in _notes(env).items()} == {
        "call_0": _RESULTS[0], "call_4": _RESULTS[4]}


def test_a_positive_id_is_an_ordinary_scroll_after_the_schema_page_is_lost(recover):
    def change(env):
        assert _trim(env)
        return ()

    _, _, db, sid = env = recover(change)
    for session_id in (sid, _OTHER):
        for message in db.get_messages(session_id):
            found = json.loads(session_search(
                db=db, current_session_id="another", session_id=session_id, around_message_id=message["id"], window=1))
            assert message["id"] in [m["id"] for m in found["messages"]]
    assert len(_notes(env)) == 2


@pytest.mark.parametrize("lost_call, whole_call", [("call_0", "call_4"), ("call_4", "call_0")])
def test_a_note_whose_original_was_lost_is_refused(recover, lost_call, whole_call):
    def change(env):
        assert _trim(env)
        return [_original_id(_notes(env)[lost_call])]

    env = recover(change)
    notes = _notes(env)
    assert _refused(_recover(env, notes[lost_call]["content"]))
    assert _recover(env, notes[whole_call]["content"]) == _RESULTS[int(whole_call[-1])]


@pytest.mark.parametrize("deleted", [False, True], ids=["note kept", "note deleted"])
def test_a_later_trim_never_answers_for_a_lost_original(recover, deleted):
    """The lost original had the highest id of the store, so without care the next original would get it."""
    old = {}

    def change(env):
        history = env[2].get_messages_as_conversation(env[3])
        assert _noted({"messages": _trim(env, history=history[:-4])}) == [0]
        old.update(_notes(env))
        original_id = _original_id(old["call_0"])
        assert env[2]._read_one("SELECT MAX(id) FROM messages")[0] == original_id
        return [original_id, *([old["call_0"]["id"]] if deleted else [])]

    env = recover(change)
    assert _refused(_recover(env, old["call_0"]["content"]))
    assert _trim(env)
    new = _notes(env)["call_4"]
    assert _refused(_recover(env, old["call_0"]["content"]))
    assert _recover(env, new["content"]) == _RESULTS[4]


@pytest.mark.parametrize("allow_partial", [False, True], ids=["whole", "partial"])
@pytest.mark.parametrize("trimmed", [False, True], ids=["never trimmed", "trimmed"])
def test_a_damaged_schema_page_does_not_stop_the_recovery(tmp_path, trimmed, allow_partial):
    """The tables of the chats can still be opened, so every message is still there to be recovered."""
    source, output = tmp_path / "state.db", tmp_path / "recovered.db"
    with SessionDB(source) as db:
        env = (None, None, db, _CHAT)
        _seed(env, _HOUR)
        if trimmed:
            assert _noted({"messages": _trim(env)}) == [0, 4]
        stored = db.get_messages(_CHAT, include_inactive=True)
    with sqlite3.connect(source) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    intact = source.read_bytes()
    page_size, pages = _btree_leaf_pages(source, 1)
    # Without the definition of a chat table only the page-level salvage above is left.
    names_a_chat = [page for page in pages if any(
        definition in intact[(page - 1) * page_size:page * page_size]
        for definition in (b"CREATE TABLE sessions", b"CREATE TABLE messages"))]
    pages = pages[pages.index(names_a_chat[-1]) + 1:]
    assert len(pages) > 1

    for page in pages:
        start = (page - 1) * page_size
        source.write_bytes(intact[:start] + b"\xa5" * page_size + intact[start + page_size:])
        report = recover_session_database(source, output, work_dir=tmp_path, allow_partial=allow_partial)
        assert report["verified"] and report["complete"] and not report["verification"]["errors"], page
        with SessionDB(output) as db:
            assert db.get_messages(_CHAT, include_inactive=True) == stored
            env = (None, None, db, _CHAT)
            opened = {call: _recover(env, note["content"]) for call, note in _notes(env).items()}
            assert opened == ({"call_0": _RESULTS[0], "call_4": _RESULTS[4]} if trimmed else {})
        for path in tmp_path.glob("recovered.db*"):
            path.unlink()
