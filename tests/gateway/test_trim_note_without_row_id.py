"""A trim note that lost the row id of its original is damaged, not an ordinary tool result.

Whatever the trim left in its metadata still tells that the visible text is only a note. So no reader may pass that
text on as the result, and no writer may drop the original that the text still leads to.
"""

from __future__ import annotations

import json

import pytest

from agent.context_compressor import salvage_grown_transcript
from gateway.platforms.api_server_openai_routes import _cap_history_tool_outputs
from hermes_state import SessionDB
from tests.agent.test_api_content_sidecar import wire_env  # noqa: F401
from tests.agent.test_cold_cache_trim import (
    _HOUR, _NOTE, _RESULTS, _only_turn_requests, _seed, _sql, _trim,  # noqa: F401
)
from tests.hermes_cli.test_sessions_repair_profiles import ACME_KEY, _run, _session, homes  # noqa: F401

_LEFT = pytest.mark.parametrize("left", [
    ("trimmed_anchor", "trimmed_timestamp"), ("trimmed_anchor",), ("trimmed_timestamp",), ("copy_shown",),
], ids="+".join)
_LINK_KEYS = {"trimmed_original", "trimmed_anchor", "trimmed_timestamp", "copy_shown"}


def _damage(env, left) -> dict:
    """Leave only the keys *left* of what the trim wrote in the metadata of the first note."""
    _, _, db, sid = env
    [note] = [m for m in db.get_messages(sid) if m["tool_call_id"] == "call_0"]
    link = {"copy_shown": True, **note["display_metadata"]}
    metadata = {key: value for key, value in link.items() if key in left or key not in _LINK_KEYS}
    _sql(env, "UPDATE messages SET display_metadata = ? WHERE id = ?", json.dumps(metadata), note["id"])
    return note


def _hide_ordinary_result(env) -> str:
    """Store a hidden tool result that is no note, though it quotes one, as a muted notification turn does."""
    _, _, db, sid = env
    quoted = "log: Recover with session_search(session_id='chat', around_message_id=-7, window=1)" + "." * 9000
    db.append_message(sid, "tool", quoted, tool_call_id="call_quote", tool_name="terminal", display_kind="hidden",
                      display_metadata={"notification_category": "diagnostic"})
    return quoted


@_LEFT
@pytest.mark.parametrize("state", ["live", "archived"])
def test_an_export_names_the_chat_and_never_writes_the_note_as_the_result(wire_env, left, state):  # noqa: F811
    _, _, db, sid = wire_env
    _seed(wire_env, _HOUR)
    assert _trim(wire_env)
    note = _damage(wire_env, left)
    if state == "archived":
        _sql(wire_env, "UPDATE messages SET active = 0, compacted = 1 WHERE id = ?", note["id"])
    db.create_session("other", "cli")
    db.append_message("other", "user", "hello")

    left_out: list = []
    assert [session["id"] for session in db.export_all(unavailable=left_out)] == ["other"]
    assert left_out == [sid]
    with pytest.raises(ValueError, match=sid):
        db.export_session(sid)
    if state == "live":
        with pytest.raises(ValueError):
            db.get_messages_as_conversation(sid, show_trimmed_originals=True)
        with pytest.raises(ValueError):
            db.materialize_trimmed_history(sid, db.get_messages_as_conversation(sid))


@_LEFT
@pytest.mark.parametrize("target_has", ["nothing", "a copy", "a copy without the original"])
def test_a_profile_move_refuses_a_damaged_note_and_keeps_the_source(homes, monkeypatch, left, target_has):  # noqa: F811
    monkeypatch.setattr("hermes_cli.sessions_cmd_repair_profiles.default_snapshot", lambda store: "snapshot")
    sid = "stray-trim"
    with SessionDB(homes["default"] / "state.db") as source, SessionDB(homes["acme"] / "state.db") as target:
        _session(source, sid, ACME_KEY, profile="acme", messages=0)
        env = (None, None, source, sid)
        _seed(env, _HOUR)
        assert _trim(env)
        chats = [env]
        if target_has != "nothing":  # an earlier run stopped between the copy and the delete
            copy = source.export_session_for_move(sid)
            assert copy is not None and target.import_moved_session(copy, profile_name="acme") == "imported"
            chats.append((None, None, target, sid))
        for chat in chats:
            _damage(chat, left)
            if target_has == "a copy without the original":
                _sql(chat, "DELETE FROM messages WHERE compacted = 2 OR tool_call_id = 'call_4'")
        before, in_target = source.export_session_for_move(sid), target.export_session_for_move(sid)

        code = _run(apply=True)
        assert source.export_session_for_move(sid) == before
        assert target.export_session_for_move(sid) == in_target
        if target_has == "nothing":
            assert code == 1 and in_target is None


@_LEFT
def test_a_rewrite_of_the_chat_keeps_the_original_of_a_damaged_note(wire_env, left):  # noqa: F811
    _, _, db, sid = wire_env
    _seed(wire_env, _HOUR)
    assert _trim(wire_env)
    note = _damage(wire_env, left)
    db.replace_messages(sid, db.get_messages_as_conversation(sid))
    row = db._read_one("SELECT content FROM messages WHERE id = ? AND compacted = 2",
                       (-int(_NOTE.search(note["content"])[2]),))
    assert row is not None and row["content"] == _RESULTS[0]


@_LEFT
def test_nothing_shortens_the_text_of_a_damaged_note(wire_env, left):  # noqa: F811
    _, _, db, sid = wire_env
    _seed(wire_env, _HOUR)
    assert _trim(wire_env)
    note = _damage(wire_env, left)
    long_note = note["content"] + " " * 9000
    _sql(wire_env, "UPDATE messages SET content = ? WHERE id = ?", long_note, note["id"])
    quoted = _hide_ordinary_result(wire_env)
    history = db.get_messages_as_conversation(sid)

    capped = {m.get("tool_call_id"): m["content"] for m in _cap_history_tool_outputs(history, 50)}
    assert capped["call_0"] == long_note
    assert capped["call_quote"] == quoted[:50] + f"...[{len(quoted) - 50} more chars]"

    salvaged = salvage_grown_transcript(history, history, budget=10**9)
    assert salvaged is not None
    shown = {m.get("tool_call_id"): m["content"] for m in salvaged}
    assert shown["call_0"] == long_note and shown["call_1"] != _RESULTS[1]


def test_an_ordinary_hidden_result_that_quotes_a_note_exports_and_moves(homes, monkeypatch):  # noqa: F811
    monkeypatch.setattr("hermes_cli.sessions_cmd_repair_profiles.default_snapshot", lambda store: "snapshot")
    sid = "stray-trim"
    with SessionDB(homes["default"] / "state.db") as source, SessionDB(homes["acme"] / "state.db") as target:
        _session(source, sid, ACME_KEY, profile="acme", messages=0)
        env = (None, None, source, sid)
        _seed(env, _HOUR)
        assert _trim(env)
        quoted = _hide_ordinary_result(env)

        def results(db):
            return [m["content"] for m in db.export_session(sid)["messages"] if m["role"] == "tool"]

        assert results(source) == [*_RESULTS, quoted]
        assert _run(apply=True) == 0 and source.get_session(sid) is None
        assert results(target) == [*_RESULTS, quoted]
