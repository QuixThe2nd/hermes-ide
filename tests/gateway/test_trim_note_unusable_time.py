"""A trim note whose stored time is a list or an object is an ordinary damaged note: a branch refuses the chat with
the error for a missing original, creates no child and leaves the source open."""

from __future__ import annotations

import json

import pytest
from aiohttp.test_utils import TestClient, TestServer

from cli import HermesCLI
from tests.agent.test_cold_cache_trim import _big, _small_rounds, _sql, _store, _trim
from tests.gateway.test_session_api import _create_session_app, adapter, session_db  # noqa: F401
from tests.hermes_cli.test_branch_command import cli_instance  # noqa: F401

_TIME = pytest.mark.parametrize("stored_time", [[1.5], [], {"at": 1.5}, {}], ids=json.dumps)


def _damaged_chat(db, sid: str, stored_time) -> list:
    """The live history of a trimmed chat whose only note has *stored_time*."""
    env = (None, None, db, sid)
    _store(env, [[("call_big", "terminal", {}, _big("result"))], *_small_rounds(0, 4)])
    assert _trim(env)
    [note] = [m for m in db.get_messages(sid) if m["tool_call_id"] == "call_big"]
    _sql(env, "UPDATE messages SET display_metadata = ? WHERE id = ?",
         json.dumps({**note["display_metadata"], "trimmed_timestamp": stored_time}), note["id"])
    return db.get_messages_as_conversation(sid)


def _assert_source_open_and_alone(db, sid: str) -> None:
    source = db.get_session(sid)
    assert source["ended_at"] is None and source["end_reason"] is None
    assert db.session_count() == 1


@_TIME
def test_expanding_the_history_reports_the_missing_original(session_db, stored_time):  # noqa: F811
    history = _damaged_chat(session_db, "parent", stored_time)
    with pytest.raises(ValueError, match="unavailable trim original"):
        session_db.materialize_trimmed_history("parent", history)


@pytest.mark.asyncio
@_TIME
async def test_an_http_fork_answers_409(adapter, session_db, stored_time):  # noqa: F811
    _damaged_chat(session_db, "parent", stored_time)
    async with TestClient(TestServer(_create_session_app(adapter))) as client:
        response = await client.post("/api/sessions/parent/fork", json={"id": "child"})
        assert response.status == 409
        assert (await response.json())["error"]["code"] == "history_unavailable"
    _assert_source_open_and_alone(session_db, "parent")


@_TIME
def test_the_branch_command_stays_in_the_source(cli_instance, session_db, stored_time):  # noqa: F811
    source = cli_instance.session_id
    cli_instance.conversation_history = _damaged_chat(session_db, source, stored_time)
    HermesCLI._handle_branch_command(cli_instance, "/branch")
    assert cli_instance.session_id == source
    _assert_source_open_and_alone(session_db, source)
