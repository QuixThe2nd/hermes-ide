"""A trim note keeps its original through every way the gateway rebuilds or rewrites a transcript.

The gateway hands its agent a rebuilt history: ``_build_gateway_agent_history`` drops the timestamps of tool
messages. Every history here is loaded by a real ``SessionStore`` and built by that function.
"""

from __future__ import annotations

import gzip
import json
import shutil
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from gateway.config import GatewayConfig
from gateway.run import _build_gateway_agent_history
from gateway.session import SessionStore
from hermes_state import SessionDB
from tests.agent.test_api_content_sidecar import _tc_resp, wire_env  # noqa: F401
from tests.agent.test_cold_cache_trim import (
    _HOUR, _NOTE, _RESULTS, _agent, _big, _noted, _only_turn_requests, _recover, _results, _run,  # noqa: F401
    _seed, _shown, _small_rounds, _sql, _store, _trim, _whole,
)
from tests.agent.test_trim_after_rotation import _assert_complete, _compact, _drop_the_middle, _notes
from tests.gateway.test_branch_routing_columns import _make_branch_runner, _make_event, _make_source
from tools.session_search_tool import session_search

_MODES = pytest.mark.parametrize("in_place", [False, True], ids=["rotation", "in place"])


@pytest.fixture()
def gateway(wire_env, tmp_path):  # noqa: F811
    """``(store, env)`` of a gateway chat; agents for ``env`` talk to the mock provider."""
    make_agent, handler, db, _ = wire_env
    store = SessionStore(sessions_dir=tmp_path / "sessions", config=GatewayConfig())
    store._db = db
    sid = store.get_or_create_session(_make_source()).session_id
    return store, (lambda **kw: make_agent(**{"session_id": sid, **kw}), handler, db, sid)


def _history(store, sid) -> list:
    history, _ = _build_gateway_agent_history(store.load_transcript(sid))
    assert not any("timestamp" in m for m in history if m["role"] == "tool")
    return history


def _compacted(store, env, in_place):
    """The chat of ``env`` after a trim and one compaction of the history the gateway built."""
    _seed(env, _HOUR)
    assert _noted({"messages": _trim(env, history=_history(store, env[3]))}) == [0, 4]
    after, _ = _compact(env, messages=_history(store, env[3]), in_place=in_place)
    entry = store.get_or_create_session(_make_source())
    entry.session_id = after[3]
    store._save()
    return after


def _compacts_itself(agent, monkeypatch) -> None:
    """Let the next turn find its history too long, and its preflight compact it, once."""
    compressor, before = agent.context_compressor, agent.context_compressor.compression_count
    compressor.protect_last_n, compressor.threshold_tokens, compressor.last_real_prompt_tokens = 14, 3000, 50_000
    monkeypatch.setattr("agent.turn_context._preflight_request_tokens",
                        lambda *_args, **_kwargs: 2000 if compressor.compression_count > before else 50_000)


def _assert_live_equals_stored(messages, env) -> None:
    fields = ("role", "content", "tool_call_id", "display_kind", "display_metadata")
    stored = {m["id"]: [m.get(f) for f in fields] for m in env[2].get_messages(env[3])}
    live = {m["_row_id"]: [m.get(f) for f in fields] for m in messages if _NOTE.search(str(m["content"]))}
    assert len(live) == 2 and live == {row_id: stored[row_id] for row_id in live}


@_MODES
def test_a_gateway_turn_that_compacts_itself_keeps_every_original(gateway, monkeypatch, in_place):
    store, env = gateway
    monkeypatch.setattr("agent.context_compressor.ContextCompressor._call_summary_llm",
                        lambda *_args, **_kwargs: "what happened so far")
    _seed(env, _HOUR)
    agent = _agent(env)
    agent.compression_in_place = in_place
    [sent], _ = _run(env, agent=agent, history=_history(store, env[3]))
    assert _noted(sent) == [0, 4]

    _compacts_itself(agent, monkeypatch)
    [compacted], result = _run(env, "next question", agent=agent, history=_history(store, env[3]))
    after = (*env[:3], agent.session_id)
    assert agent.context_compressor.compression_count == 1 and (after[3] == env[3]) is in_place
    assert {key for m in compacted["messages"] for key in m} <= {key for m in sent["messages"] for key in m}
    assert "trimmed_" not in json.dumps(compacted)
    _assert_live_equals_stored(result["messages"], after)
    _assert_complete(after)

    again, _ = _compact(after, messages=_history(store, after[3]), in_place=in_place)
    if not in_place:
        assert env[2].delete_session(env[3]) and env[2].delete_session(after[3])
    _assert_complete(again)
    assert [hit["session_id"] for hit in env[2].search_messages('"old skill"')] == [again[3]]


@pytest.mark.parametrize("key", ["trimmed_original", "trimmed_anchor", "trimmed_timestamp"])
def test_a_note_without_a_required_key_names_no_original(gateway, key):
    _, env = gateway
    _seed(env, _HOUR)
    assert _trim(env)
    _sql(env, "UPDATE messages SET display_metadata = json_remove(display_metadata, ?)", f"$.{key}")
    after, _ = _compact(env, messages=env[2].get_messages_as_conversation(env[3]), in_place=False)
    for chat in (env, after):
        notes = _notes(chat)
        assert len(notes) == 2 and all(_recover(chat, note["content"])["success"] is False for note in notes)
        shown = [m["content"] for messages in _shown(chat) for m in messages if m["role"] == "tool"]
        assert shown and not {_RESULTS[0], _RESULTS[4]} & set(shown)
    assert not env[2]._read_all("SELECT id FROM messages WHERE session_id = ? AND compacted = 2", (after[3],))
    left_out: list = []
    env[2].export_all(unavailable=left_out)
    assert set(left_out) == {env[3], after[3]}


@pytest.mark.asyncio
@pytest.mark.parametrize("in_place", [False, True], ids=["rotation", "in place"])
async def test_the_compress_command_keeps_every_original(gateway, monkeypatch, in_place):
    store, env = gateway
    _compacted(store, env, in_place)
    entry = store.get_or_create_session(_make_source())
    before = (*env[:3], entry.session_id)
    agent = _agent(before)
    agent.session_id, agent.compression_in_place = before[3], in_place
    agent.context_compressor.compress = _drop_the_middle
    monkeypatch.setattr("run_agent.AIAgent", lambda **_kwargs: agent)
    runner = _make_branch_runner(store)
    monkeypatch.setattr(runner, "_resolve_session_agent_runtime", lambda **_kwargs: ("m", {"api_key": "k"}))
    monkeypatch.setattr(runner, "_resolve_session_reasoning_config", lambda **_kwargs: None)
    monkeypatch.setattr(runner, "_cleanup_agent_resources_off_loop", AsyncMock())

    assert "Compressed" in await runner._handle_compress_command(_make_event("/compress"))
    after = (*env[:3], store.get_or_create_session(_make_source()).session_id)
    assert (after[3] == before[3]) is in_place
    _assert_complete(after)
    if not in_place:
        assert env[2].delete_session(env[3]) and env[2].delete_session(before[3])
        _assert_complete(after)


@pytest.mark.asyncio
@_MODES
async def test_the_hygiene_compaction_keeps_every_original(gateway, monkeypatch, tmp_path, in_place):
    """Hygiene itself always compacts in place; ``in_place`` is how the chat was compacted before."""
    from tests.gateway.test_session_hygiene import _make_cooldown_runner

    store, env = gateway
    before = _compacted(store, env, in_place)
    agent = _agent(before)
    agent.session_id = before[3]
    agent.context_compressor.compress = _drop_the_middle
    runner, _, event = _make_cooldown_runner(monkeypatch, tmp_path, lambda **_kwargs: agent, env[2], before[3])
    runner.session_store.load_transcript = store.load_transcript
    runner.session_store.rewrite_transcript = store.rewrite_transcript
    await runner._handle_message(event)
    assert agent._last_compaction_in_place and agent.session_id == before[3]
    _assert_complete(before)


@pytest.mark.asyncio
@_MODES
async def test_retry_and_undo_keep_the_originals_of_the_turns_that_stay(gateway, monkeypatch, in_place):
    store, env = gateway
    after = _compacted(store, env, in_place)
    runner = _make_branch_runner(store)
    monkeypatch.setattr(runner, "_handle_message", AsyncMock(return_value="answered again"))
    assert await runner._handle_retry_command(_make_event("/retry")) == "answered again"
    _assert_complete(after)

    first, second = [m["content"] for m in _notes(after)]
    await runner._handle_undo_command(_make_event("/undo 2"))  # questions 5 and 4
    [question] = env[2]._read_all(
        "SELECT max(id) FROM messages WHERE session_id = ? AND content = 'question 4'", (after[3],))
    assert _recover(after, first) == _RESULTS[0] and _recover(after, second)["success"] is False
    assert all(m["content"] != _RESULTS[4] for m in env[2].get_messages(after[3]))
    env[2].restore_rewound(after[3], question[0])
    assert [_recover(after, note) for note in (first, second)] == [_RESULTS[0], _RESULTS[4]]


@_MODES
def test_an_edited_message_hides_only_the_originals_of_its_own_turn(gateway, in_place):
    store, env = gateway
    after = _compacted(store, env, in_place)
    before = _shown(after)
    first, second = [m["content"] for m in _notes(after)]
    question = max(m["id"] for m in env[2].get_messages(after[3]) if m["content"] == "question 4")
    assert store.rewind_session(after[3], target_row=question)["turns_undone"] == 3
    assert _recover(after, first) == _RESULTS[0] and _recover(after, second)["success"] is False
    env[2].restore_rewound(after[3], question)
    assert _shown(after) == before
    _assert_complete(after)


@pytest.mark.asyncio
@_MODES
async def test_a_branch_of_a_compacted_chat_holds_the_full_results(gateway, in_place):
    store, env = gateway
    after = _compacted(store, env, in_place)
    await _make_branch_runner(store)._handle_branch_command(_make_event("/branch independent"))
    child = store.get_or_create_session(_make_source()).session_id
    assert child != after[3] and env[2].delete_session(after[3])
    results = [(m["content"], m["api_content"]) for m in env[2].get_messages(child) if m["role"] == "tool"]
    assert [results.count((text, _whole(text))) for text in (_RESULTS[0], _RESULTS[4])] == [1, 1]
    assert not any(_NOTE.search(text) for text, _ in results)


def test_a_chat_compacted_in_place_moves_to_another_profile(gateway, tmp_path):
    store, env = gateway
    _compacted(store, env, True)
    make_agent, handler, db, sid = env
    with SessionDB(tmp_path / "other.db") as other:
        other.create_session("resident", "discord")  # takes row ids, so every moved row gets a new one
        for n in range(5):
            other.append_message("resident", "user", f"unrelated {n}")
        payload = db.export_session_for_move(sid)
        assert other.import_moved_session(payload, profile_name="other") == "imported"
        assert db.delete_moved_session(sid, expected=payload)
        store._db = other
        moved = ((lambda **kw: make_agent(**{"session_db": other, "session_id": sid, **kw})), handler, other, sid)
        _assert_complete(moved)
        again, _ = _compact(moved, messages=_history(store, sid), in_place=False)
        assert other.delete_session(sid)
        _assert_complete(again)


def test_rebuilt_messages_expand_to_the_full_results(gateway):
    store, env = gateway
    _seed(env, _HOUR)
    assert _trim(env)
    unsaved = {"role": "user", "content": "not stored yet"}
    expanded = env[2].materialize_trimmed_history(env[3], [*_history(store, env[3]), unsaved])
    results = [(m["content"], m["api_content"]) for m in expanded if m["role"] == "tool"]
    assert results == [(text, _whole(text)) for text in _RESULTS] and expanded[-1] == unsaved

    [note, _] = _notes(env)
    for lost in ("content", "tool_call_id"):
        with pytest.raises(ValueError, match="unavailable trim original"):
            env[2].materialize_trimmed_history(env[3], [{k: v for k, v in note.items() if k != lost}])


@_MODES
def test_equal_results_under_one_call_id_keep_their_own_originals(gateway, in_place):
    """Some providers reuse call ids, so only the recorded row and its time tell the two rounds apart."""
    store, env = gateway
    text = _big("same file")
    same = [("call_0", "terminal", {"command": "make"}, text)]
    _store(env, [same, *_small_rounds(1, 3), same, *_small_rounds(5, 2)])
    times = [m["timestamp"] for m in env[2].get_messages(env[3]) if m["content"] == text]
    assert _noted({"messages": _trim(env, history=_history(store, env[3]))}) == [0, 4]
    after, _ = _compact(env, messages=_history(store, env[3]), in_place=in_place)
    if not in_place:
        assert env[2].delete_session(env[3])

    def windows():
        for session_id, row_id in [_NOTE.search(m["content"]).groups() for m in _notes(after)]:
            yield json.loads(session_search(
                db=env[2], current_session_id=after[3], session_id=session_id, around_message_id=int(row_id), window=1))

    found = [next(m for m in window["messages"] if m["id"] == window["around_message_id"]) for window in windows()]
    assert [m["content"] for m in found] == [text, text]
    assert [m["timestamp"] for m in found] == times
    assert [m["content"] for m in _shown(after)[1] if m["role"] == "tool"].count(text) == 2
    env[2].rewind_user_turn(after[3], -3)
    # As without a trim: the archive of an in-place compaction still shows the turn that was taken back.
    assert [m["content"] for m in _shown(after)[1] if m["role"] == "tool"].count(text) == (2 if in_place else 1)


@_MODES
def test_a_stale_row_id_never_reaches_another_result(gateway, in_place):
    """Another round used the same call id, and the note of the first names its row."""
    store, env = gateway
    _store(env, [[("call_0", "terminal", {}, _big("mine"))], *_small_rounds(1, 3),
                 [("call_0", "terminal", {}, _big("foreign"))], *_small_rounds(5, 2)])
    assert _noted({"messages": _trim(env)}) == [0, 4]
    db, sid = env[2:]
    mine, foreign = _notes(env)
    own, other = (m["display_metadata"]["trimmed_original"] for m in (mine, foreign))
    _sql(env, "DELETE FROM messages WHERE id = ?", own)
    _sql(env, "UPDATE messages SET content = replace(content, ?, ?), display_metadata = json_set(display_metadata, "
              "'$.trimmed_original', ?, '$.trimmed_anchor', ?) WHERE id = ?",
         f"around_message_id={-own},", f"around_message_id={-other},", other, -other, mine["id"])

    def assert_unavailable(chat):
        for shown in _shown(chat):
            assert [m["content"] for m in shown if m["role"] == "tool"].count(_big("foreign")) == 1
        with pytest.raises(ValueError, match="unavailable"):
            chat[2].export_session(chat[3])
        with pytest.raises(ValueError, match="unavailable"):
            chat[2].materialize_trimmed_history(chat[3], _history(store, chat[3]))

    assert_unavailable(env)
    with pytest.raises(ValueError, match="missing trim original"), SessionDB(Path(db.db_path).with_name("o.db")) as target:
        target.import_moved_session(db.export_session_for_move(sid), profile_name="other")
    after, _ = _compact(env, messages=_history(store, sid), in_place=in_place)
    assert_unavailable(after)


@_MODES
def test_a_database_from_before_the_feature_trims_and_compacts(gateway, tmp_path, in_place):
    """``state_before_cold_trim.db.gz`` was written by the code of 5e10ea1226d, with the chat of ``_seed``."""
    fixture = Path(__file__).resolve().parents[1] / "fixtures/state_before_cold_trim.db.gz"
    with gzip.open(fixture) as packed, open(tmp_path / "old.db", "wb") as unpacked:
        shutil.copyfileobj(packed, unpacked)
    store, (make_agent, handler, _, _) = gateway
    with SessionDB(tmp_path / "old.db") as db:
        store._db = db
        env = (lambda **kw: make_agent(**{"session_db": db, "session_id": "sess-wire", **kw}), handler, db, "sess-wire")
        before = _shown(env)
        assert [m["content"] for m in before[0] if m["role"] == "tool"] == _RESULTS
        agent = _agent(env)
        [sent], _ = _run(env, agent=agent, history=_history(store, env[3]))
        assert _noted(sent) == [0, 4]
        for now, then in zip(_shown(env), before):
            assert now[:len(then)] == then
        after, _ = _compact(env, agent, _history(store, env[3]), in_place=in_place)
        if not in_place:
            assert db.delete_session(env[3])
        _assert_complete(after)
        [again], _ = _run(after, "go on", agent=agent, history=_history(store, after[3]))
        assert sum(bool(_NOTE.search(text)) for text in _results(again)) == 2
