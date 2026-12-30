"""The call a trim note prints leads to its original for every session id the store accepts.

Session ids come from API clients too, so an id can hold the characters that end a string literal. The model copies
the printed call, and every reader of a trimmed chat parses the id back out of it.
"""

from __future__ import annotations

import ast
import json
import re

import pytest

from agent.context_compressor import _build_recovery_footer
from tests.agent.test_api_content_sidecar import wire_env  # noqa: F401
from tests.agent.test_cold_cache_trim import (
    _HOUR, _RESULTS, _only_turn_requests, _seed, _shown, _sql, _trim, _whole,  # noqa: F401
)
from tests.agent.test_trim_after_rotation import _compact
from tools.session_search_tool import session_search

_IDS = {
    "ordinary": "20260812_135300_abc001",
    "apostrophe": "it's",
    "double quote": 'say "hi"',
    "backslash": "back\\slash\\",
    "looks escaped": "it\\u0027s",
    "non-ASCII": "Gespräch/日本 🐟",
    "slash": "team/chat",
    "outer spaces": " padded ",
    "control characters": "two\nlines\x00\t",
    "looks like a link": "a', around_message_id=-1, window=1)]",
}
_EVERY_ID = pytest.mark.parametrize("sid", list(_IDS.values()), ids=list(_IDS))
_FULL = [_RESULTS[0], _RESULTS[4]]


def _call(text: str) -> dict:
    """The arguments of the printed call, read as the Python it is written in."""
    call = "session_search(" + text.split("session_search(", 1)[1].rsplit("window=1)", 1)[0] + "window=1)"
    return {argument.arg: ast.literal_eval(argument.value) for argument in ast.parse(call, mode="eval").body.keywords}


def _open(env, note: str) -> str:
    """What the model gets for the call it copied from *note*."""
    call = _call(note)
    found = json.loads(session_search(db=env[2], current_session_id="another", **call))
    return next((m["content"] for m in found.get("messages", []) if m["id"] == call["around_message_id"]), found)


def _trimmed(env, sid):
    env = (*env[:3], sid)
    _seed(env, _HOUR)
    assert _trim(env)
    return env


def _notes(env) -> list:
    return [m for m in env[2].get_messages(env[3]) if "trimmed_original" in (m.get("display_metadata") or {})]


def _assert_every_reader_shows_the_full_text(env) -> None:
    _, _, db, sid = env
    for shown in _shown(env):
        assert [text for text in (m["content"] for m in shown if m["role"] == "tool") if text in _FULL] == _FULL
    exported = [(m["content"], m["api_content"]) for m in db.export_session(sid)["messages"] if m["active"]]
    assert all((text, _whole(text)) in exported for text in _FULL)
    in_sql = db._read_all(
        f"SELECT {db.SHOWN_CONTENT_SQL} FROM messages WHERE session_id = ? AND active = 1 ORDER BY id", (sid,))
    assert [row[0] for row in in_sql if row[0] in _FULL] == _FULL


@_EVERY_ID
def test_the_printed_call_opens_the_original(wire_env, sid):  # noqa: F811
    env = _trimmed(wire_env, sid)
    notes = _notes(env)
    assert [_call(note["content"])["session_id"] for note in notes] == [sid, sid]
    assert [_open(env, note["content"]) for note in notes] == _FULL
    _assert_every_reader_shows_the_full_text(env)


@_EVERY_ID
@pytest.mark.parametrize("in_place", [False, True], ids=["rotation", "in place"])
def test_a_compaction_keeps_the_originals_of_every_id(wire_env, sid, in_place):  # noqa: F811
    after, _ = _compact(_trimmed(wire_env, sid), in_place=in_place)
    assert in_place or after[2].delete_session(sid)
    notes = _notes(after)
    assert [_open(after, note["content"]) for note in notes] == _FULL
    _assert_every_reader_shows_the_full_text(after)


@pytest.mark.parametrize("sid", [_IDS[name] for name in ("apostrophe", "double quote", "backslash", "non-ASCII")])
def test_a_note_that_holds_the_id_as_it_stands_is_still_read(wire_env, sid):  # noqa: F811
    """Notes written before the id was escaped. Their call may not be valid, their chat has to be."""
    env = _trimmed(wire_env, sid)
    for note in _notes(env):
        text = re.sub(r"session_id='.*', around", lambda _: f"session_id='{sid}', around", note["content"])
        _sql(env, "UPDATE messages SET content = ? WHERE id = ?", text, note["id"])
    _assert_every_reader_shows_the_full_text(env)
    after, _ = _compact(env, in_place=False)
    assert env[2].delete_session(sid)
    _assert_every_reader_shows_the_full_text(after)


@_EVERY_ID
def test_the_summary_footer_names_the_session(sid):
    call = re.search(r"session_search\(.*'\)", _build_recovery_footer(sid, 100_000), re.DOTALL)[0]
    arguments = ast.parse(call, mode="eval").body.keywords
    assert {a.arg: ast.literal_eval(a.value) for a in arguments}["session_id"] == sid
