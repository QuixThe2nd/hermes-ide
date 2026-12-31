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
    _HOUR, _RESULTS, _age, _agent, _only_turn_requests, _seed, _shown, _sql, _trim, _whole,  # noqa: F401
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


# The longest id the API takes, of characters that each need six in the printed call: its notes alone are longer
# than the size from which a compaction shortens the older results of the running turn.
_LONGEST_ID = "'" * 256


def _long_turn_result(n: int) -> str:
    return f"result {n}:" + "x" * (12_000 if n < 4 else 3_000)


def _trimmed_in_a_long_turn(env, sid):
    """Twelve tool rounds of one turn: the first four are notes, the others hold ordinary results."""
    env = (*env[:3], sid)
    rows = []
    for n in range(20):
        rows += [{"role": "user", "content": f"question {n} " + "q" * 4000},
                 {"role": "assistant", "content": f"answer {n} " + "a" * 4000}]
    rows.append({"role": "user", "content": "do all of it"})
    for n in range(12):
        rows += [
            {"role": "assistant", "content": "", "tool_calls": [{"id": f"call_{n}", "type": "function", "function": {
                "name": "read_file", "arguments": json.dumps({"path": f"f{n}"})}}]},
            {"role": "tool", "content": _long_turn_result(n), "tool_call_id": f"call_{n}", "tool_name": "read_file"}]
    rows.append({"role": "assistant", "content": "all done"})
    env[2].create_session(sid, source="cli")
    env[2].replace_messages(sid, rows)
    _age(env, _HOUR)
    assert _trim(env)
    assert len(_notes(env)) == 4
    return env


@pytest.mark.parametrize("sid", [_IDS["ordinary"], _LONGEST_ID], ids=["ordinary", "longest"])
@pytest.mark.parametrize("in_place", [False, True], ids=["rotation", "in place"])
def test_a_compaction_leaves_the_notes_of_the_running_turn_whole(wire_env, monkeypatch, sid, in_place):  # noqa: F811
    monkeypatch.setattr(
        "agent.context_compressor.ContextCompressor._call_summary_llm", lambda *_args, **_kwargs: "what happened so far")
    env = _trimmed_in_a_long_turn(wire_env, sid)
    agent = _agent(env)
    agent.session_id = sid
    after, live = _compact(env, agent, compress=agent.context_compressor.compress, in_place=in_place)

    results = {m["tool_call_id"]: m["content"] for m in live if m["role"] == "tool"}
    assert len(results) == 12
    full = [_long_turn_result(n) for n in range(4)]
    assert [_open(after, results[f"call_{n}"]) for n in range(4)] == full
    exported = {m["tool_call_id"]: m["content"] for m in after[2].export_session(after[3])["messages"]
                if m["role"] == "tool" and m["active"]}
    assert [exported[f"call_{n}"] for n in range(4)] == full
    # An ordinary result this old is still shortened, and a recent one is not.
    assert "demoted at compaction" in results["call_4"] and len(results["call_4"]) < len(_long_turn_result(4))
    assert results["call_11"] == _long_turn_result(11)


def test_a_compaction_leaves_equal_notes_whole(wire_env):  # noqa: F811
    """Only a repeated ordinary result may give way to a reference to its later copy."""
    env = _trimmed_in_a_long_turn(wire_env, _LONGEST_ID)
    notes = [m for m in env[2].get_messages_as_conversation(env[3]) if m["role"] == "tool"][:4]
    ordinary = {"role": "tool", "content": "same text " * 50, "tool_call_id": "again", "tool_name": "read_file"}
    pruned, _ = _agent(env).context_compressor._prune_old_tool_results(
        [ordinary, *notes, *notes, ordinary], protect_tail_count=10)
    assert [m["content"] for m in pruned[1:-1]] == [m["content"] for m in notes] * 2
    assert "Duplicate tool output" in pruned[0]["content"] and pruned[-1] == ordinary
