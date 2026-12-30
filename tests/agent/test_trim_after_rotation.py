"""A rotated chat owns the originals behind its trim notes.

With ``compression.in_place: false`` a compaction continues the chat in a child session, and the parent is
deleted later: by hand, by auto-prune or with its own parent. The rotations here run through a real agent, once
with the history the store loads and once with the one the gateway builds from it.
"""

from __future__ import annotations

import json

import pytest

from gateway.config import GatewayConfig
from gateway.run import _build_gateway_agent_history
from gateway.session import SessionStore
from hermes_state_sessions import _delete_delegate_children
from tests.agent.test_api_content_sidecar import wire_env  # noqa: F401
from tests.agent.test_cold_cache_trim import (
    _HOUR, _NOTE, _RESULTS, _agent, _noted, _only_turn_requests, _recover, _results, _roles_and_texts, _run,  # noqa: F401
    _seed, _shown, _sql, _trim, _whole,
)
from tools.session_search_tool import session_search


def _stored_history(db, sid) -> list:
    return db.get_messages_as_conversation(sid, include_row_ids=True)


_load_history = _stored_history


@pytest.fixture(autouse=True, params=["stored history", "gateway history"])
def _history_source(request, monkeypatch, tmp_path):
    def built_by_the_gateway(db, sid):
        store = SessionStore(sessions_dir=tmp_path / "gateway", config=GatewayConfig())
        monkeypatch.setattr(store, "_db_for_session_id", lambda _sid: db)
        return _build_gateway_agent_history(store.load_transcript(sid))[0]

    if request.param == "gateway history":
        monkeypatch.setattr(f"{__name__}._load_history", built_by_the_gateway)


def _drop_the_middle(messages, *_args, **_kwargs):
    """A compaction that keeps rounds 0 and 4 to 6, so both notes stay, whatever the token budgets are."""
    kept = next(i for i, m in enumerate(messages) if m["content"] == ("question 3" if _seen(messages, "question 1")
                                                                       else "question 4"))
    return [*messages[:4], {"role": "user", "content": "what happened so far", "_compressed_summary": True},
            {"role": "assistant", "content": "noted"}, *messages[kept:]]


def _seen(messages, text) -> bool:
    return any(m["content"] == text for m in messages)


def _compact(env, agent=None, messages=None, compress=_drop_the_middle, *, in_place):
    """Compact the chat of ``env``; returns the env of the chat it continues in and the live messages."""
    make_agent, handler, db, sid = env
    if agent is None:
        agent = _agent(env)
        agent.session_id = sid
        agent._session_init_model_config = json.loads(db.get_session(sid).get("model_config") or "{}")
    agent.compression_in_place = in_place
    agent.context_compressor.compress = compress
    live, _ = agent._compress_context(messages or _load_history(db, sid), "sys", approx_tokens=120_000, force=True)
    assert (agent.session_id == sid) is in_place
    return (make_agent, handler, db, agent.session_id), live


def _rotate(env, agent=None, messages=None, compress=_drop_the_middle):
    """Compact the chat of ``env`` into a child session; returns the child's env and the live messages."""
    child, live = _compact(env, agent, messages, compress, in_place=False)
    assert env[2].get_session(env[3])["end_reason"] == "compression"
    return child, live


def _trimmed_and_rotated(env, *, marker=None):
    _seed(env, _HOUR)
    if marker:
        env[2].create_session("spawner", "cli")
        _sql(env, "UPDATE sessions SET parent_session_id = 'spawner', model_config = ? WHERE id = ?",
             json.dumps({marker: "spawner"}), env[3])
    assert _noted({"messages": _trim(env)}) == [0, 4]
    return _rotate(env)


def _notes(env) -> list:
    return [m for m in env[2].get_messages(env[3]) if m["role"] == "tool" and _NOTE.search(m["content"])]


def _assert_complete(env, count=2) -> None:
    """The chat of ``env`` needs no other session for its exact results."""
    _, _, db, sid = env
    expected = [_RESULTS[0], _RESULTS[4]][:count]
    notes = _notes(env)
    assert len(notes) == count
    assert [_recover(env, note["content"]) for note in notes] == expected
    for shown in _shown(env):
        results = [m["content"] for m in shown if m["role"] == "tool"]
        assert [results.count(text) for text in expected] == [1] * count
        assert not any(_NOTE.search(text) for text in results)
    everything = {session["id"]: session for session in db.export_all()}
    for exported in (db.export_session(sid), db.export_session_lineage(sid), everything[sid]):
        results = [(m["content"], m["api_content"]) for m in exported["messages"] if m["role"] == "tool" and m["active"]]
        assert not any(_NOTE.search(text) for text, _ in results)
        assert all((text, _whole(text)) in results for text in expected)


def _prune(db, sid) -> None:
    def age(conn):
        conn.execute("UPDATE messages SET timestamp = timestamp - 9000000 WHERE session_id = ?", (sid,))
        conn.execute("UPDATE sessions SET started_at = started_at - 9000000, ended_at = ended_at - 9000000, "
                     "last_activity_at = last_activity_at - 9000000 WHERE id = ?", (sid,))

    db._execute_write(age)
    assert db.prune_sessions(older_than_days=90) == 1


def _move(db, sid) -> None:
    assert db.delete_moved_session(sid, expected=db.export_session_for_move(sid))


def _cascade(db, sid) -> None:
    def do(conn):
        conn.execute("UPDATE sessions SET parent_session_id = 'spawner', model_config = ? WHERE id = ?",
                     ('{"_delegate_from": "spawner"}', sid))
        _delete_delegate_children(conn, ["spawner"])

    db.create_session("spawner", "cli")
    db._execute_write(do)


_DELETIONS = {
    "delete_session": lambda db, sid: db.delete_session(sid),
    "delete_sessions": lambda db, sid: db.delete_sessions([sid]),
    "prune_sessions": _prune,
    "delegate cascade": _cascade,
    "profile move": _move,
}


@pytest.mark.parametrize("route", _DELETIONS)
def test_deleting_the_parent_leaves_the_rotated_chat_complete(wire_env, route):  # noqa: F811
    child, _ = _trimmed_and_rotated(wire_env)
    _assert_complete(child)
    _DELETIONS[route](wire_env[2], wire_env[3])
    assert wire_env[2].get_session(wire_env[3]) is None and wire_env[2].get_session(child[3])
    _assert_complete(child)


def test_a_rotated_chat_moves_to_another_profile_without_its_parent(wire_env, tmp_path):  # noqa: F811
    from hermes_state import SessionDB

    child, _ = _trimmed_and_rotated(wire_env)
    make_agent, handler, db, sid = child
    other = SessionDB(tmp_path / "other.db")
    try:
        payload = db.export_session_for_move(sid)
        assert other.import_moved_session(payload, profile_name="other") == "imported"
        assert db.delete_moved_session(sid, expected=payload)
        _assert_complete((make_agent, handler, other, sid))
    finally:
        other.close()


@pytest.mark.parametrize("marker", ["_delegate_from", "_branched_from"])
def test_a_rotated_delegate_or_branch_is_complete_with_and_without_its_parent(wire_env, marker):  # noqa: F811
    child, _ = _trimmed_and_rotated(wire_env, marker=marker)
    db = wire_env[2]
    assert marker in db.get_session(child[3])["model_config"]
    _assert_complete(child)
    assert db.delete_session(wire_env[3])
    _assert_complete(child)


@pytest.mark.parametrize("deleted", [(0,), (1,), (0, 1), (1, 0)])
def test_any_earlier_session_of_a_chain_can_be_deleted(wire_env, deleted):  # noqa: F811
    middle, _ = _trimmed_and_rotated(wire_env)
    last, _ = _rotate(middle)
    db, chain = wire_env[2], (wire_env[3], middle[3])
    _assert_complete(last)
    for n in deleted:
        assert db.delete_session(chain[n])
        _assert_complete(last)


def test_the_compressor_leaves_the_notes_it_keeps_intact(wire_env, monkeypatch):  # noqa: F811
    """The note of a skill is longer than the size at which compaction shortens a tool result."""
    _seed(wire_env, _HOUR)
    assert _trim(wire_env)
    monkeypatch.setattr(
        "agent.context_compressor.ContextCompressor._call_summary_llm", lambda *_args, **_kwargs: "what happened so far")
    agent = _agent(wire_env)
    agent.context_compressor.protect_last_n = 12
    child, _ = _rotate(wire_env, agent, compress=agent.context_compressor.compress)
    assert len(_notes(child)[-1]["content"]) > 200
    _assert_complete(child)


def test_a_running_chat_continues_with_exactly_what_was_stored(wire_env):  # noqa: F811
    """The turn trims, the same agent rotates, and the next request must match a restarted one."""
    _seed(wire_env, _HOUR)
    agent = _agent(wire_env)
    [sent], result = _run(wire_env, agent=agent, history=_load_history(wire_env[2], wire_env[3]))
    assert _noted(sent) == [0, 4]
    child, live = _rotate(wire_env, agent, result["messages"])
    db = wire_env[2]
    stored = db.get_messages(child[3])
    fields = ("role", "content", "tool_call_id", "display_kind", "display_metadata")
    assert [[m.get(f) for f in fields] for m in live] == [[m.get(f) for f in fields] for m in stored]
    assert [m["_row_id"] for m in live] == [m["id"] for m in stored]
    assert db.delete_session(wire_env[3])
    _assert_complete(child)

    [warm], _ = _run(child, "go on", agent=agent, history=live)
    restarted = _agent(child)
    restarted.session_id = child[3]
    [again], _ = _run(child, "and on", agent=restarted)
    assert _results(warm) == _results(again)


def test_the_gateway_rewrite_of_a_rotated_chat_keeps_the_originals(wire_env):  # noqa: F811
    """``/compress`` and session hygiene store the child once more after the rotation."""
    child, live = _trimmed_and_rotated(wire_env)
    db = wire_env[2]
    db.replace_messages(child[3], live)
    assert db.delete_session(wire_env[3])
    _assert_complete(child)
    db.replace_messages(child[3], [{"role": "user", "content": "fresh start"}])
    assert not db._read_all("SELECT id FROM messages WHERE session_id = ? AND content <> 'fresh start'", (child[3],))


@pytest.mark.parametrize("relation", ["unrelated", "branch parent", "reset parent"])
def test_a_rotation_takes_no_original_from_another_chat(wire_env, relation):  # noqa: F811
    _seed(wire_env, _HOUR)
    _, _, db, sid = wire_env
    assert _trim(wire_env)
    forged = [m for m in db.get_messages(sid) if m["role"] == "tool" and _NOTE.search(m["content"])]
    config = {"branch parent": {"_branched_from": sid}, "reset parent": {"_reset_from": sid}}.get(relation)
    db.create_session("other", "cli", model_config=config,
                      parent_session_id=None if relation == "unrelated" else sid)
    if relation != "unrelated":
        db.end_session(sid, "compression")
    db.replace_messages("other", forged)
    db.publish_compression_child(
        parent_session_id="other", child_session_id="other-child", source="cli", model_config=config,
        messages=forged, require_compression_lease=False)
    rows = db._read_all("SELECT content FROM messages WHERE session_id IN ('other', 'other-child')")
    assert len(rows) == 2 * len(forged) and all(_NOTE.search(row[0]) for row in rows)
    shown = db.get_messages("other-child", include_compacted=True)
    assert not any(m["content"] in _RESULTS for m in shown)
    with pytest.raises(ValueError, match="unavailable"):
        db.export_session("other-child")


def test_a_missing_original_does_not_block_the_rotation(wire_env):  # noqa: F811
    _seed(wire_env, _HOUR)
    assert _trim(wire_env)
    _sql(wire_env, "DELETE FROM messages WHERE compacted = 2 AND tool_call_id = 'call_0'")
    child, _ = _rotate(wire_env)
    lost, kept = _notes(child)
    assert _recover(child, lost["content"])["success"] is False
    assert _recover(child, kept["content"]) == _RESULTS[4]


def test_undo_and_restore_work_on_the_rotated_chat(wire_env):  # noqa: F811
    child, _ = _trimmed_and_rotated(wire_env)
    _, _, db, sid = child
    assert db.delete_session(wire_env[3])
    before = _shown(child)
    note = _notes(child)[1]["content"]
    db.rewind_user_turn(sid, -3)
    assert all(m["content"] != _RESULTS[4] for shown in _shown(child) for m in shown)
    assert not db.search_messages('"old skill"') and _recover(child, note)["success"] is False
    [question] = db._read_all("SELECT id FROM messages WHERE session_id = ? AND content = 'question 4'", (sid,))
    db.restore_rewound(sid, question[0])
    assert _shown(child) == before
    _assert_complete(child)


def _without_repeats(shown) -> list:
    """A chat built by the gateway shows a carried tool result twice, trimmed or not: once where it was archived
    and once in the compacted chat, where the copy got a new time. The trim stores the old time again, so its
    results show once. Only the last copy is compared."""
    last = {text: index for index, (role, text) in enumerate(shown) if role == "tool"}
    return [(role, text) for index, (role, text) in enumerate(shown) if role != "tool" or last[text] == index]


@pytest.mark.parametrize("deleted", [False, True])
def test_a_trimmed_chat_looks_like_an_untrimmed_one_after_a_rotation(wire_env, deleted):  # noqa: F811
    from agent.insights import InsightsEngine

    seen = []
    for trimmed in (False, True):
        env = (*wire_env[:3], f"sess-{trimmed}")
        db = env[2]
        _seed(env, _HOUR)
        if trimmed:
            assert _trim(env)
        child, _ = _rotate(env)
        if deleted:
            assert db.delete_session(env[3])
        history = db.get_resume_conversations(child[3])[1]
        found = [json.loads(session_search(db=db, current_session_id="another", detail="full", query=word, **more))
                 for word, more in (("answer", {}), ("old", {"role_filter": "tool"}))]
        report = InsightsEngine(db).generate()
        seen.append((
            [_without_repeats(_roles_and_texts(shown)) for shown in _shown(child)],
            _without_repeats(_roles_and_texts([m for m in history if m.get("display_kind") != "hidden"])),
            [sorted((hit["role"], hit["session_id"] == child[3]) for hit in db.search_messages(word))
             for word in ("old", "answer", '"old skill"')],
            [[_roles_and_texts(result["messages"]) for result in answer["results"]] for answer in found],
            db.get_session(child[3])["message_count"],
            report["overview"]["tool_messages"], report["overview"]["total_messages"], report["tools"],
        ))
        for sid in (env[3], child[3]):
            db.delete_session(sid)
    assert seen[0] == seen[1]
    assert len(seen[0][3][1]) == 1
