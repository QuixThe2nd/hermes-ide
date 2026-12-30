"""Taking back a trimmed turn leaves a chat that exports like one that was never trimmed.

An in-place compaction archives a copy of every trim note. When the user then takes back the turn of such a note,
its original is marked as undone while the archived copy still names it. Trim, compaction, ``/undo`` and ``/save``
run through the real gateway code, on a trimmed chat and on an untrimmed control.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.config import GatewayConfig, Platform
from gateway.session import SessionStore
from hermes_state import SessionDB
from tests.agent.test_api_content_sidecar import wire_env  # noqa: F401
from tests.agent.test_cold_cache_trim import (
    _HOUR, _NOTE, _RESULTS, _agent, _noted, _only_turn_requests, _seed, _sql, _trim, _whole,  # noqa: F401
)
from tests.agent.test_trim_after_rotation import _compact, _drop_the_middle
from tests.gateway.test_branch_routing_columns import _make_branch_runner, _make_event, _make_source
from tests.gateway.test_trimmed_history import _history

_KEPT, _UNDONE = 2, -1
_FIELDS = ("role", "content", "api_content", "tool_call_id", "tool_name", "tool_calls", "active", "compacted")


@pytest.fixture()
def chats(wire_env, tmp_path):  # noqa: F811
    """Two gateway chats with one session id, each in its own store: ``{trimmed: (store, env)}``."""
    make_agent, handler, _, sid = wire_env
    found = {}
    for trimmed in (True, False):
        db = SessionDB(tmp_path / f"trimmed-{trimmed}.db")
        store = SessionStore(sessions_dir=tmp_path / f"sessions-{trimmed}", config=GatewayConfig())
        store._db = db
        found[trimmed] = store, (
            lambda db=db, **kw: make_agent(**{"session_db": db, "session_id": sid, **kw}), handler, db, sid)
    yield found
    for _, env in found.values():
        env[2].close()


def _enter(store, sid) -> None:
    entry = store.get_or_create_session(_make_source())
    entry.session_id = sid
    store._save()


async def _hygiene(store, env, monkeypatch, tmp_path) -> None:
    from tests.gateway.test_session_hygiene import _make_cooldown_runner

    agent = _agent(env)
    agent.session_id = env[3]
    agent.context_compressor.compress = _drop_the_middle
    runner, _, event = _make_cooldown_runner(monkeypatch, tmp_path, lambda **_kwargs: agent, env[2], env[3])
    runner.session_store.load_transcript = store.load_transcript
    runner.session_store.rewrite_transcript = store.rewrite_transcript
    await runner._handle_message(event)
    assert agent._last_compaction_in_place and agent.session_id == env[3]


async def _take_back_the_trimmed_turn(chat, trimmed, mode, monkeypatch, tmp_path):
    """Trim, compact as *mode* says and undo questions 4 to 6; returns the env of the chat it continues in."""
    store, env = chat
    _enter(store, env[3])
    _seed(env, _HOUR)
    if trimmed:
        assert _noted({"messages": _trim(env, history=_history(store, env[3]))}) == [0, 4]
    env, _ = _compact(env, messages=_history(store, env[3]), in_place=mode == "in place")
    _enter(store, env[3])
    if mode == "rotation, then hygiene":
        with monkeypatch.context() as patch:
            await _hygiene(store, env, patch, tmp_path)
    await _make_branch_runner(store)._handle_undo_command(_make_event("/undo 3"))
    live = [m["content"] for m in env[2].get_messages(env[3])]
    assert not any(f"question {n}" in live for n in (4, 5, 6))
    return env


async def _saved(store) -> dict:
    runner, adapter, documents = _make_branch_runner(store), MagicMock(), []
    adapter.send_document = AsyncMock(
        side_effect=lambda **kw: documents.append(Path(kw["file_path"]).read_text(encoding="utf-8")))
    runner.adapters, runner._profile_adapters = {Platform.DISCORD: adapter}, {}
    assert await runner._handle_save_command(_make_event("/save json chat.json")) == "Export complete."
    return json.loads(documents[0])


def _messages(session) -> list:
    return [[m.get(field) for field in _FIELDS] for m in session["messages"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["in place", "rotation", "rotation, then hygiene"])
async def test_an_undone_trimmed_turn_exports_like_an_untrimmed_one(chats, monkeypatch, tmp_path, mode):
    exports = []
    for trimmed, chat in chats.items():
        env = await _take_back_the_trimmed_turn(chat, trimmed, mode, monkeypatch, tmp_path)
        _, _, db, sid = env
        lineage = db.export_session_lineage(sid)
        with SessionDB(tmp_path / f"adopted-{trimmed}.db") as adopted:
            adopted.adopt_session_lineage_from(db, sid, retire_donor=False)
            moved = [[m.get(field) for field in _FIELDS] for m in adopted.get_messages(sid)]
        found = {
            "/save": _messages(await _saved(chat[0])),
            "session": _messages(db.export_session(sid)),
            "lineage": [_messages(part) for part in (lineage, *lineage.get("segments", []))],
            # Only the first part of a rotated chat is named alike in both stores.
            "all": sorted((_messages(session) for session in db.export_all()), key=json.dumps),
            "adopted": moved,
        }
        for name in ("/save", "session", "adopted"):
            live = [m for m in found[name] if m[0] == "tool"]
            assert ["tool", _RESULTS[0], _whole(_RESULTS[0])] in [m[:3] for m in live], name
            assert not any(m[1] == _RESULTS[4] or _NOTE.search(str(m[1])) for m in live), name
        exports.append(found)
    assert exports[0] == exports[1]


@pytest.mark.asyncio
async def test_a_lost_undone_original_still_stops_the_export_and_is_named(chats, monkeypatch, tmp_path):
    env = await _take_back_the_trimmed_turn(chats[True], True, "in place", monkeypatch, tmp_path)
    _sql(env, "DELETE FROM messages WHERE compacted = ?", _UNDONE)
    left_out: list = []
    exported = {session["id"] for session in env[2].export_all(unavailable=left_out)}
    assert env[3] not in exported and left_out == [env[3]]
    with pytest.raises(ValueError, match=env[3]):
        env[2].export_session(env[3])


# What a note's metadata may look like, and whether it still names the original. ``None`` removes the key.
_LINKS = {
    "as written": ({}, True),
    "no id": ({"trimmed_original": None}, False),
    "no anchor": ({"trimmed_anchor": None}, False),
    "no time": ({"trimmed_timestamp": None}, False),
    "text id": ({"trimmed_original": str}, False),
    "float id": ({"trimmed_original": float}, False),
    "text anchor": ({"trimmed_anchor": str}, False),
    "float anchor": ({"trimmed_anchor": float}, False),
    "positive anchor and link": ({"trimmed_anchor": abs}, False),
    "text time": ({"trimmed_timestamp": str}, False),
    "integer time": ({"trimmed_timestamp": int}, False),
}


@pytest.mark.parametrize("original", [_KEPT, _UNDONE], ids=["kept", "undone"])
@pytest.mark.parametrize("active, compacted", [(1, 0), (0, 1), (0, 0)], ids=["live", "archived", "undone note"])
@pytest.mark.parametrize("link", _LINKS)
def test_python_and_sql_accept_the_same_originals(wire_env, link, active, compacted, original):  # noqa: F811
    """Mission Control resolves notes in SQL, every other reader in Python."""
    changes, valid = _LINKS[link]
    _seed(wire_env, _HOUR)
    assert _trim(wire_env)
    _, _, db, sid = wire_env
    # Whole seconds, so that a time stored as an integer is still the right time.
    _sql(wire_env, "UPDATE messages SET timestamp = CAST(timestamp AS INTEGER)")
    _sql(wire_env, "UPDATE messages SET display_metadata = json_set(display_metadata, '$.trimmed_timestamp', "
                   "CAST(CAST(json_extract(display_metadata, '$.trimmed_timestamp') AS INTEGER) AS REAL)) "
                   "WHERE display_kind = 'hidden'")
    _sql(wire_env, "UPDATE messages SET compacted = ? WHERE compacted = ?", original, _KEPT)
    notes = [m for m in db.get_messages(sid) if "trimmed_original" in (m.get("display_metadata") or {})]
    for note in notes:
        metadata = dict(note["display_metadata"])
        if link.startswith("positive"):
            _sql(wire_env, "UPDATE messages SET content = replace(content, 'around_message_id=-', 'around_message_id=') "
                           "WHERE id = ?", note["id"])
        for key, change in changes.items():
            value = metadata.pop(key)
            if change:
                metadata[key] = change(value)
        _sql(wire_env, "UPDATE messages SET display_metadata = ?, active = ?, compacted = ? WHERE id = ?",
             json.dumps(metadata), active, compacted, note["id"])

    as_stored = {m["id"]: m["content"] for m in db.get_messages(sid, include_inactive=True)}
    shown = {m["id"]: m["content"] for m in db.get_messages(sid, include_inactive=True, show_trimmed_originals=True)}
    in_python = [shown[note["id"]] for note in notes]
    in_sql = [db._read_one(f"SELECT {db.SHOWN_CONTENT_SQL} FROM messages WHERE id = ?", (note["id"],))[0]
              for note in notes]
    resolves = valid and (original == _KEPT or not active)
    assert in_python == in_sql == ([_RESULTS[0], _RESULTS[4]] if resolves else [as_stored[n["id"]] for n in notes])
