"""The full text a cold trim keeps is storage, never a chat's newest message.

The trim stores the original of a shortened tool result as a new row behind the whole chat. Readers that take the
row with the highest id (session status, the idle check of the auto-update) or the latest time have to see the same
chat as before. Every comparison is against a chat that went through the same steps without a trim.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing, nullcontext
from unittest.mock import AsyncMock

import pytest

from gateway.config import GatewayConfig
from gateway.session import SessionStore
from hermes_cli.session_lost_and_found import stub_missing_parent_sessions
from hermes_cli.session_recovery import _reconstruct_missing_sessions
from hermes_state import SessionDB
from plugins.auto_update.idle import evaluate_idle
from plugins.mission_control.queries import load_last_tools
from tests.agent.test_api_content_sidecar import wire_env  # noqa: F401
from tests.agent.test_cold_cache_trim import (
    _HOUR, _agent, _big, _noted, _only_turn_requests, _seed, _small_rounds, _sql, _store, _trim,  # noqa: F401
)
from tests.agent.test_trim_after_rotation import _drop_the_middle
from tests.gateway.test_branch_routing_columns import _make_branch_runner, _make_event, _make_source

_LAST = "(SELECT max(id) FROM messages)"
# The state a chat can stop in, as a change to its last row, and the status that state has.
_ENDINGS = {
    "finished": (None, "complete"),
    "interrupted": (f"DELETE FROM messages WHERE id = {_LAST}", "interrupted"),
    "failed": (f"UPDATE messages SET finish_reason = 'error' WHERE id = {_LAST}", "error"),
}


@pytest.fixture()
def gateway_chat(wire_env, tmp_path, monkeypatch):  # noqa: F811
    """``open(name)`` returns ``(store, env)`` of a gateway chat in a store of its own."""
    make_agent, handler, _, sid = wire_env
    opened = []
    # A rotation rebuilds the system prompt, and that runs git on the launch directory: a second each in this checkout.
    monkeypatch.chdir(tmp_path)

    def open_chat(name):
        db = SessionDB(tmp_path / f"{name}.db")
        opened.append(db)
        store = SessionStore(sessions_dir=tmp_path / name, config=GatewayConfig())
        store._db = db
        entry = store.get_or_create_session(_make_source())
        entry.session_id = sid
        store._save()
        return store, (lambda **kw: make_agent(**{"session_db": db, "session_id": sid, **kw}), handler, db, sid)

    yield open_chat
    for db in opened:
        db.close()


def _compress_in_cli(_store, env, _monkeypatch) -> None:
    from cli import HermesCLI

    _, _, db, sid = env
    cli = HermesCLI.__new__(HermesCLI)
    cli.agent, cli.session_id, cli._pending_title = _agent(env), sid, None
    cli.agent.compression_in_place = False
    cli.agent.context_compressor.compress = _drop_the_middle
    cli.conversation_history = db.get_messages_as_conversation(sid, include_row_ids=True)
    cli._busy_command = lambda _message, **_kwargs: nullcontext()
    cli._manual_compress("/compress")
    assert cli.session_id != sid and db.get_session(cli.session_id)["parent_session_id"] == sid


async def _compress_in_gateway(store, env, monkeypatch, in_place) -> None:
    agent = _agent(env)
    agent.compression_in_place = in_place
    agent.context_compressor.compress = _drop_the_middle
    runner = _make_branch_runner(store)
    monkeypatch.setattr("run_agent.AIAgent", lambda **_kwargs: agent)
    monkeypatch.setattr(runner, "_resolve_session_agent_runtime", lambda **_kwargs: ("m", {"api_key": "k"}))
    monkeypatch.setattr(runner, "_resolve_session_reasoning_config", lambda **_kwargs: None)
    monkeypatch.setattr(runner, "_cleanup_agent_resources_off_loop", AsyncMock())
    assert "Compressed" in await runner._handle_compress_command(_make_event("/compress"))
    assert (store.get_or_create_session(_make_source()).session_id == env[3]) is in_place


def _seen(env) -> dict:
    """What the readers of the newest row say, with the sessions in the order they were created."""
    _, _, db, _ = env
    ids = [row["id"] for row in db._read_all("SELECT id FROM sessions ORDER BY rowid", ())]
    statuses = db.session_lifecycle_statuses(ids)
    listed = {s["id"]: s["last_active"] for s in db.list_sessions_rich(project_compression_tips=False,
                                                                     include_children=True, limit=50)}
    return {
        "status": [statuses[sid] for sid in ids],
        "idle": [b.code for b in evaluate_idle(idle_minutes=180, db_path=db.db_path).blockers],
        "last active": [listed[sid] - listed[ids[0]] > 60 for sid in ids if sid in listed],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", _ENDINGS)
@pytest.mark.parametrize("then", ["nothing", "cli rotation", "gateway rotation", "gateway in place"])
async def test_a_trimmed_chat_has_the_status_of_an_untrimmed_one(gateway_chat, monkeypatch, then, ending):
    change, status = _ENDINGS[ending]
    seen = []
    for trimmed in (False, True):
        store, env = gateway_chat(f"trimmed-{trimmed}")
        _seed(env, _HOUR)
        if change:
            _sql(env, change)
        assert not trimmed or _noted({"messages": _trim(env)}) == [0, 4]
        if then == "nothing":
            assert env[2].session_lifecycle_statuses([env[3]]) == {env[3]: status}
        elif then == "cli rotation":
            _compress_in_cli(store, env, monkeypatch)
        else:
            await _compress_in_gateway(store, env, monkeypatch, then == "gateway in place")
        seen.append(_seen(env))
    assert seen[1] == seen[0]


def test_the_status_query_seeks_one_row_per_session(wire_env, monkeypatch):  # noqa: F811
    """No scan of the table or of a whole chat, however many originals lie behind its last message."""
    _seed(wire_env, _HOUR)
    assert _trim(wire_env)
    _, _, db, sid = wire_env
    asked = []
    with db._read_ctx() as conn:
        conn.set_trace_callback(asked.append)
        monkeypatch.setattr(db, "_read_ctx", lambda: nullcontext(conn))
        db.session_lifecycle_statuses([sid, "another"])
        conn.set_trace_callback(None)
        [query] = [text for text in asked if "finish_reason" in text]
        plan = [row["detail"] for row in conn.execute(f"EXPLAIN QUERY PLAN {query}")]
    assert any("USING INDEX idx_messages_session_id (session_id=?)" in step or
               "USING COVERING INDEX idx_messages_session_id (session_id=?)" in step for step in plan), plan
    assert not any(step.startswith("SCAN") and "messages" in step for step in plan), plan
    assert not any("TEMP B-TREE" in step for step in plan), plan


@pytest.mark.asyncio
@pytest.mark.parametrize("then", ["nothing", "cli rotation", "gateway rotation", "gateway in place"])
async def test_a_trimmed_chat_has_as_many_messages_as_an_untrimmed_one(gateway_chat, monkeypatch, then):
    counts = []
    for trimmed in (False, True):
        store, env = gateway_chat(f"trimmed-{trimmed}")
        _seed(env, _HOUR)
        assert not trimmed or _noted({"messages": _trim(env)}) == [0, 4]
        if then == "cli rotation":
            _compress_in_cli(store, env, monkeypatch)
        elif then != "nothing":
            await _compress_in_gateway(store, env, monkeypatch, then == "gateway in place")
        db = env[2]
        counts.append([db.message_count(), *(db.message_count(row["id"]) for row in db._read_all(
            "SELECT id FROM sessions ORDER BY rowid", ()))])
    assert counts[1] == counts[0] and counts[0][0] == sum(counts[0][1:])


@pytest.mark.parametrize("finish_reason, blockers", [
    ("stop", ["recent_activity"]), (None, ["streaming", "recent_activity"]),
], ids=["finished", "streaming"])
def test_the_idle_check_reads_the_last_message_of_a_trimmed_chat(wire_env, finish_reason, blockers):  # noqa: F811
    """A finished chat has no unanswered work, and a streaming one still holds back an update."""
    _seed(wire_env, _HOUR)
    _, _, db, _ = wire_env
    _sql(wire_env, f"UPDATE messages SET finish_reason = ? WHERE id = {_LAST}", finish_reason)
    for trimmed in (False, True):
        assert not trimmed or _trim(wire_env)
        assert [b.code for b in evaluate_idle(idle_minutes=180, db_path=db.db_path).blockers] == blockers, trimmed


@pytest.mark.parametrize("trimmed", [False, True])
@pytest.mark.parametrize("rebuild", [_reconstruct_missing_sessions, stub_missing_parent_sessions])
def test_a_rebuilt_session_counts_the_messages_it_had(wire_env, tmp_path, rebuild, trimmed):  # noqa: F811
    """Recovery makes a new row for a session it lost, with the message count of the chat and not of the table."""
    _seed(wire_env, _HOUR)
    _, _, db, sid = wire_env
    messages = len(db.get_messages(sid))
    assert not trimmed or _trim(wire_env)
    with closing(sqlite3.connect(tmp_path / "copy.db", isolation_level=None)) as copy:
        with db._read_ctx() as conn:
            conn.backup(copy)
        copy.execute("PRAGMA foreign_keys = OFF")
        copy.execute("DELETE FROM sessions")
        kept = rebuild(copy)["messages_retained"]
        assert copy.execute("SELECT id, message_count FROM sessions").fetchall() == [(sid, messages)]
        assert kept == copy.execute("SELECT count(*) FROM messages").fetchone()[0]


def test_other_inactive_rows_still_count_as_the_newest(wire_env):  # noqa: F811
    """Only a kept original is skipped: a chat whose last turn was taken back keeps the status it had."""
    _seed(wire_env, _HOUR)
    _, _, db, sid = wire_env
    db.append_message(sid, "user", "never mind")
    db.rewind_user_turn(sid, 1)
    assert db.session_lifecycle_statuses([sid]) == {sid: "interrupted"}


@pytest.mark.asyncio
async def test_retrying_a_trimmed_turn_does_not_leave_its_time_behind(gateway_chat, monkeypatch):
    """``/retry`` removes the note; the original it leaves is no sign of life."""
    store, env = gateway_chat("retried")
    _, _, db, sid = env
    calls = [("old", "read_file", {"path": "a"}, _big("old")), *(call for [call] in _small_rounds(1, 9))]
    _store(env, [*_small_rounds(0, 1), calls])
    db.set_session_pinned(sid, True)
    assert _trim(env)
    runner = _make_branch_runner(store)
    monkeypatch.setattr(runner, "_handle_message", AsyncMock(return_value="answered again"))
    assert await runner._handle_retry_command(_make_event("/retry")) == "answered again"

    left = db.get_messages(sid)
    assert left[-1]["content"] == "answer 0"
    _sql(env, "UPDATE sessions SET last_activity_at = NULL, started_at = 1")
    [listed] = [row for row in db.list_sessions_rich() if row["id"] == sid]
    db.create_session("newer", source="cli")
    [_, pinned] = db.list_sessions_rich(limit=1, include_pinned=True)
    assert pinned["id"] == sid and listed["last_active"] == pinned["last_active"] == left[-1]["timestamp"]


def test_the_last_tool_of_a_chat_is_not_the_one_whose_result_was_trimmed(wire_env):  # noqa: F811
    """Results of one batch may share their time, and then the row with the highest id wins."""
    calls = [("old", "terminal", {}, _big("old")), *(call for [call] in _small_rounds(1, 9))]
    _store(wire_env, [calls])
    _sql(wire_env, "UPDATE messages SET timestamp = (SELECT max(timestamp) FROM messages) - 5 WHERE role = 'tool'")
    _, _, db, sid = wire_env

    def last_tools():
        with db._read_ctx() as conn:
            return load_last_tools(conn, [sid])

    # The trim runs after the read: without WAL a reader holds the store's only connection, and its lock.
    assert last_tools() == {sid: "read_file"}
    assert _trim(wire_env)
    assert last_tools() == {sid: "read_file"}


def test_a_kept_original_never_looks_newer_than_the_newest_message(wire_env):  # noqa: F811
    """The turn's start asks how long the chat was idle, by time and not by row id."""
    _, _, db, sid = wire_env
    _seed(wire_env, _HOUR)
    current = {"role": "user", "content": "continue"}
    before = db.newest_message_at(sid, except_message=current)
    assert _trim(wire_env)
    newest_row = db._read_one("SELECT compacted, timestamp FROM messages ORDER BY id DESC LIMIT 1", ())
    assert newest_row["compacted"] == 2 and newest_row["timestamp"] < before
    assert db.newest_message_at(sid, except_message=current) == before
