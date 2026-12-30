"""A live trim note that does not lead to its own original never costs the chat that original.

Its text is then the only trace of the full result, so a rewrite or an undo has to spare every original of the same
tool call. Notes that do lead to their original still let a rewrite delete the ones nobody can reach.
"""

from __future__ import annotations

import json

import pytest

from tests.agent.test_api_content_sidecar import wire_env  # noqa: F401
from tests.agent.test_cold_cache_trim import (
    _HOUR, _RESULTS, _big, _only_turn_requests, _seed, _small_rounds, _sql, _store, _trim, _whole,  # noqa: F401
)
from tests.gateway.test_trimmed_history import gateway  # noqa: F401

_MISSING = object()
_ROW_IDS = {
    "valid": lambda own, other: own,
    "missing": lambda own, other: _MISSING,
    "0": lambda own, other: 0,
    "-1": lambda own, other: -1,
    "negated": lambda own, other: -own,
    "1": lambda own, other: 1,
    "1000000": lambda own, other: 1_000_000,
    "of another note": lambda own, other: other,
}


def _note(env, call: str) -> dict:
    [note] = [m for m in env[2].get_messages(env[3], include_inactive=True)
              if m["tool_call_id"] == call and "trimmed_timestamp" in (m["display_metadata"] or {})]
    return note


def _set(env, call: str, **changes) -> None:
    note = _note(env, call)
    metadata = {k: v for k, v in {**note["display_metadata"], **changes}.items() if v is not _MISSING}
    _sql(env, "UPDATE messages SET display_metadata = ? WHERE id = ?", json.dumps(metadata), note["id"])


def _originals(env, *states: int) -> list:
    """Text and sidecar of every stored original, by default of those a note can still lead to."""
    return sorted(
        (row["content"], row["api_content"]) for row in env[2]._read_all(
            "SELECT content, api_content, compacted FROM messages WHERE session_id = ? AND active = 0", (env[3],))
        if row["compacted"] in (states or (2,)))


def _stored(*results: str) -> list:
    return sorted((text, _whole(text)) for text in results)


@pytest.mark.parametrize("writer", ["rewrite_transcript", "replace_messages"])
@pytest.mark.parametrize("row_id", _ROW_IDS.values(), ids=_ROW_IDS)
def test_a_full_rewrite_keeps_the_original_of_a_note_with_a_wrong_row_id(gateway, row_id, writer):  # noqa: F811
    store, env = gateway
    _, _, db, sid = env
    _seed(env, _HOUR)
    assert _trim(env)
    own, other = (_note(env, call)["display_metadata"]["trimmed_original"] for call in ("call_0", "call_4"))
    _set(env, "call_0", trimmed_original=row_id(own, other))

    for _ in range(2):  # the second rewrite reads what the first one stored
        if writer == "rewrite_transcript":
            assert store.rewrite_transcript(sid, store.load_transcript(sid))
        else:
            db.replace_messages(sid, db.get_messages_as_conversation(sid))
        assert _originals(env) == _stored(_RESULTS[0], _RESULTS[4])


def test_a_note_without_an_original_of_its_own_spares_no_other_call(gateway):  # noqa: F811
    store, env = gateway
    _seed(env, _HOUR)
    assert _trim(env)
    _set(env, "call_0", trimmed_original=0)
    history = [m for m in store.load_transcript(env[3]) if m.get("tool_call_id") != "call_4"]
    assert store.rewrite_transcript(env[3], history)
    assert _originals(env, 2, -1) == _stored(_RESULTS[0])


@pytest.mark.parametrize("kept", [(0, 1), (0,), (1,), ()], ids=str)
def test_valid_notes_leave_no_unreachable_original_when_a_call_id_repeats(gateway, kept):  # noqa: F811
    store, env = gateway
    results = [_big("first"), _big("second")]
    _store(env, [*([("again", "terminal", {}, text)] for text in results), *_small_rounds(0, 4)])
    assert _trim(env)
    history = store.load_transcript(env[3])
    notes = [m for m in history if m.get("tool_call_id") == "again"]
    assert len(notes) == 2 and len(_originals(env)) == 2
    dropped = [note for n, note in enumerate(notes) if n not in kept]
    assert store.rewrite_transcript(env[3], [m for m in history if not any(m is note for note in dropped)])
    assert _originals(env, 2, -1) == _stored(*(results[n] for n in kept))


def _undo(env, store) -> None:
    env[2].rewind_user_turn(env[3], 4)


def _drop_from_live_rows(env, store) -> None:
    history = [m for m in store.load_transcript(env[3]) if m.get("tool_call_id") != "call_4"]
    assert store.rewrite_transcript(env[3], history, active_only=True)


def _supersede(env, store) -> None:
    env[2].supersede_tool_results(env[3], [
        {"role": "tool", "content": "new result", "tool_call_id": "call_4", "tool_name": "skill_view"}], ["call_4"])


@pytest.mark.parametrize("take_back", [_undo, _drop_from_live_rows, _supersede])
def test_taking_back_a_note_that_names_the_original_of_another_call_does_not_lose_it(gateway, take_back):  # noqa: F811
    store, env = gateway
    _seed(env, _HOUR)
    assert _trim(env)
    own = _note(env, "call_0")["display_metadata"]["trimmed_original"]
    _set(env, "call_0", trimmed_original=0)
    _set(env, "call_4", trimmed_original=own)
    take_back(env, store)
    assert _stored(_RESULTS[0])[0] in _originals(env)
    assert store.rewrite_transcript(env[3], store.load_transcript(env[3]))
    assert _originals(env) == _stored(_RESULTS[0])


@pytest.mark.parametrize("damage", [
    {}, {"trimmed_original": 0}, {"trimmed_anchor": -1}, {"trimmed_timestamp": 5},
], ids=["valid", "row id", "anchor", "time"])
@pytest.mark.parametrize("damaged", ["before the undo", "after the undo"])
def test_a_note_restored_after_an_undo_keeps_its_original_in_a_full_rewrite(gateway, damage, damaged):  # noqa: F811
    store, env = gateway
    _, _, db, sid = env
    _seed(env, _HOUR)
    assert _trim(env)
    question = next(m["id"] for m in db.get_messages(sid) if m["content"] == "question 4")
    if damaged == "before the undo":
        _set(env, "call_4", **damage)
    db.rewind_user_turn(sid, 4)
    if damaged == "after the undo":
        _set(env, "call_4", **damage)
    db.restore_rewound(sid, question)
    assert store.rewrite_transcript(sid, store.load_transcript(sid))
    assert _originals(env, 2, -1) == _stored(_RESULTS[0], _RESULTS[4])


def test_a_full_rewrite_deletes_the_original_of_a_note_that_was_taken_back(gateway):  # noqa: F811
    store, env = gateway
    _seed(env, _HOUR)
    assert _trim(env)
    env[2].rewind_user_turn(env[3], 4)
    assert _originals(env, -1) == _stored(_RESULTS[4])
    assert store.rewrite_transcript(env[3], store.load_transcript(env[3]))
    assert _originals(env, 2, -1) == _stored(_RESULTS[0])
