"""Old tool results become recoverable notes once the provider prompt cache has expired.

Every turn runs through ``AIAgent.run_conversation`` against a mock provider and a real SessionDB. The
decision table is shared with the Go contract (internal/coldtrim/testdata/trim_cases.json).
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent.cold_cache_trim import trim_old_results
from hermes_state_timeline import get_session_messages_around
from tests.agent.test_api_content_sidecar import _chat_requests, _tc_resp, _text_resp, wire_env  # noqa: F401
from tests.agent.test_codex_app_server_persist import _make_turn
from tools.session_search_tool import session_search

_TABLE = json.loads(
    (Path(__file__).resolve().parents[2] / "internal/coldtrim/testdata/trim_cases.json").read_text(encoding="utf-8"))
_NOTE = re.compile(r"session_search\(session_id='([^']+)', around_message_id=(-?\d+), window=1\)")
_HOUR = 3600.0

# Two routes through one proxy, as the cache policy sorts them: this client adds cache markers to requests on the
# first, and on the second the proxy or provider caches without any.
_MARKED = {"provider": "custom:litellm", "api_mode": "chat_completions", "model": "claude-sonnet-4"}
_UNMARKED = {"provider": "custom:litellm", "api_mode": "codex_responses", "model": "chat-main"}
_ROUTES = pytest.mark.parametrize("route", [_MARKED, _UNMARKED], ids=["marked", "unmarked"])


def _big(label: str) -> str:
    return f"{label}:" + "x" * 12_000


# One question, tool call, result and answer each. The last two rounds are within the newest 8 messages.
_ROUNDS = [
    ("read_file", {"path": "a"}, _big("old")),
    ("terminal", {"command": "make"}, json.dumps({"output": _big("failed"), "exit_code": 2})),
    ("read_file", {"path": "b"}, "small"),
    ("skill_view", {"name": "deploy"}, _big("skill in use")),
    ("skill_view", {"name": "unused"}, _big("old skill")),
    ("read_file", {"path": "c"}, _big("recent 1")),
    ("read_file", {"path": "d"}, _big("recent 2")),
]
_RESULTS = [result for _, _, result in _ROUNDS]


def _seed(env, idle: float) -> None:
    _store(env, [[(f"call_{n}", *call)] for n, call in enumerate(_ROUNDS)], idle)


def _store(env, rounds, idle: float = _HOUR) -> None:
    """Store a finished chat whose last reply is ``idle`` seconds old. A round is a question, one assistant
    message with the given (id, tool, args, result) calls, their results and an answer."""
    _, _, db, sid = env
    rows: list = []
    for n, calls in enumerate(rounds):
        rows += [
            {"role": "user", "content": f"question {n}", "platform_message_id": f"p{n}"},
            {"role": "assistant", "content": "", "reasoning": "why", "finish_reason": "tool_calls", "tool_calls": [
                {"id": call_id, "type": "function", "function": {"name": tool, "arguments": json.dumps(args)}}
                for call_id, tool, args, _ in calls]},
            *({"role": "tool", "content": result, "tool_call_id": call_id, "tool_name": tool,
               "api_content": _whole(result)} for call_id, tool, _, result in calls),
            {"role": "assistant", "content": f"answer {n}", "token_count": n},
        ]
    last_reply = time.time() - idle
    for back, row in enumerate(reversed(rows)):
        row["timestamp"] = last_reply - back
    db.create_session(sid, source="cli")
    db.replace_messages(sid, rows)
    if db._read_one("SELECT 1 FROM pragma_table_info('sessions') WHERE name = 'last_model_send_at'"):
        _sql(env, "UPDATE sessions SET last_model_send_at = NULL WHERE id = ?", sid)


def _small_rounds(first: int, count: int) -> list:
    return [[(f"call_{n}", "read_file", {"path": f"s{n}"}, "small")] for n in range(first, first + count)]


def _sql(env, statement: str, *params) -> None:
    env[2]._execute_write(lambda conn: conn.execute(statement, params))


def _age(env, seconds: float) -> None:
    # A note names its original by the time that row was stored, so the recorded time ages with the rows. Python writes
    # it, as the trim does: json_replace() of SQLite 3.50 keeps 15 digits, and the note then names another time.
    def age(conn):
        conn.execute("UPDATE messages SET timestamp = timestamp - ?", (seconds,))
        notes = conn.execute("SELECT id, display_metadata FROM messages "
                             "WHERE json_extract(display_metadata, '$.trimmed_timestamp') IS NOT NULL").fetchall()
        for row_id, stored in notes:
            metadata = json.loads(stored)
            metadata["trimmed_timestamp"] -= seconds
            conn.execute("UPDATE messages SET display_metadata = ? WHERE id = ?", (json.dumps(metadata), row_id))

    env[2]._execute_write(age)
    if env[2]._read_one("SELECT 1 FROM pragma_table_info('sessions') WHERE name = 'last_model_send_at'"):
        _sql(env, "UPDATE sessions SET last_model_send_at = last_model_send_at - ? WHERE id = ?", seconds, env[3])


def _pass_time(monkeypatch, seconds: float) -> None:
    """Let time go by for the store and for a running agent alike."""
    now = time.time
    monkeypatch.setattr(time, "time", lambda: now() + seconds)


@pytest.fixture(autouse=True)
def _only_turn_requests(monkeypatch):
    """These providers resolve, so the background title call would reach the mock and take a queued reply."""
    monkeypatch.setattr("agent.title_generator.maybe_auto_title", lambda *_args, **_kwargs: None)


def _configure(text: str) -> None:
    Path(os.environ["HERMES_HOME"], "config.yaml").write_text(text, encoding="utf-8")


def _agent(env, tools=("read_file", "session_search"), route=_MARKED):
    agent = env[0](**route)
    agent.valid_tool_names = set(tools)
    return agent


def _run(env, prompt="continue with deploy", *, agent=None, history=None, replies=(), **kwargs):
    """Run one turn, by default as a restarted process; returns the raw requests and the result."""
    _, handler, db, sid = env
    agent = agent or _agent(env)  # first: its context-length probe also takes a queued response
    handler.captured_requests.clear()
    handler.response_queue[:] = [*replies, _text_resp("done")]
    result = agent.run_conversation(
        prompt, conversation_history=history or db.get_messages_as_conversation(sid), task_id="t", **kwargs)
    return _chat_requests(handler), result


def _sent(request) -> list:
    """The transcript as the model reads it: cache markers move between requests, text must not."""
    def text(content):
        return content if isinstance(content, str) else "".join(part.get("text", "") for part in content or [])
    if "input" in request:
        return request["input"]
    return [(m["role"], text(m.get("content")), m.get("tool_calls")) for m in request["messages"]]


def _results(request) -> list:
    if "input" in request:
        return [item["output"] for item in request["input"] if item.get("type") == "function_call_output"]
    return [text for role, text, _ in _sent(request) if role == "tool"]


def _noted(request) -> list:
    return [n for n, text in enumerate(_results(request)) if _NOTE.search(text)]


def _whole(result: str) -> str:
    return f"{result}\n\nmachine note"


def _trim(env, session_id=None, history=None):
    """Shorten the stored chat as the start of a cold turn does, without running the turn."""
    _, _, db, sid = env
    agent = SimpleNamespace(_session_db=db, session_id=session_id or sid)
    history = history or db.get_messages_as_conversation(agent.session_id)
    return trim_old_results(agent, [*history, {"role": "user", "content": "continue with deploy"}])


def _rows(env) -> dict:
    with env[2]._read_ctx() as conn:
        return {row["id"]: dict(row) for row in conn.execute("SELECT * FROM messages ORDER BY id")}


def _shown(env) -> list:
    """The chat as each display reader returns it, without its hidden rows and the row ids."""
    _, _, db, sid = env
    page = db.get_messages(sid, include_compacted=True)
    readers = [
        page,
        db.get_messages_as_conversation(sid, include_compacted=True),
        db.get_resume_conversations(sid)[1],
        get_session_messages_around(db, sid, page[0]["id"], limit=200)["messages"],
    ]
    return [[
        {k: v for k, v in m.items() if k not in ("id", "active", "compacted", "display_order")}
        for m in messages if m.get("display_kind") != "hidden"] for messages in readers]


def _recover(env, text: str, current_session_id=None):
    """The text the call named in a note returns."""
    [(session_id, row_id)] = _NOTE.findall(text)
    found = json.loads(session_search(
        db=env[2], current_session_id=current_session_id or env[3], session_id=session_id,
        around_message_id=int(row_id), window=1))
    return next((m["content"] for m in found.get("messages", []) if m["id"] == int(row_id)), found)


@pytest.mark.parametrize("restarted, trimmed", [(True, {0, 4}), (False, {0, 4, 5})])
def test_cold_resume_sends_notes_and_keeps_them_for_the_turn(wire_env, monkeypatch, restarted, trimmed):  # noqa: F811
    _seed(wire_env, _HOUR if restarted else 1)
    agent = history = None
    if not restarted:
        agent = _agent(wire_env)
        [warm], result = _run(wire_env, "deploy", agent=agent)
        assert _results(warm) == [_whole(r) for r in _RESULTS]
        history = result["messages"]
        _pass_time(monkeypatch, _HOUR)

    (first, second), _ = _run(
        wire_env, agent=agent, history=history, replies=[_tc_resp("read_file", '{"path": "/nonexistent"}')])

    for n, (text, original) in enumerate(zip(_results(first), _RESULTS, strict=True)):
        if n in trimmed:
            assert _NOTE.search(text) and _ROUNDS[n][0] in text and f"{len(original):,}" in text
            assert "machine note" not in text
        else:
            assert text == _whole(original)
    assert "skill_view(name='unused')" in _results(first)[4]
    assert _sent(second)[:len(_sent(first))] == _sent(first)


def test_a_route_without_markers_trims_after_the_configured_lifetime(wire_env):  # noqa: F811
    _configure("prompt_caching: {automatic_cache_lifetime_seconds: 600}")
    _seed(wire_env, 700)
    agent = _agent(wire_env, route=_UNMARKED)
    assert agent._use_prompt_caching is False

    (first, second), _ = _run(wire_env, agent=agent, replies=[_tc_resp("read_file", '{"path": "/nonexistent"}')])
    assert _noted(first) == [0, 4]
    assert _sent(second)[:len(_sent(first))] == _sent(first)


@pytest.mark.parametrize("route, caching, idle", [
    (_MARKED, "cache_ttl: 5m", 5),
    (_MARKED, "cache_ttl: 1h", 1800),
    (_UNMARKED, "automatic_cache_lifetime_seconds: 600", 500),
    (_UNMARKED, "automatic_cache_lifetime_seconds: 7200", 5000),
    (_UNMARKED, "", 3500),
])
def test_warm_request_is_byte_identical_to_the_feature_being_off(wire_env, route, caching, idle):  # noqa: F811
    bodies = []
    for enabled in ("true", "false"):
        _configure(f"prompt_caching: {{{caching}}}\ncompression: {{trim_after_cache_expiry: {enabled}}}\n")
        _seed(wire_env, idle)
        [request], _ = _run(wire_env, agent=_agent(wire_env, route=route))
        bodies.append(json.dumps(request))
    assert bodies[0] == bodies[1]
    assert _results(json.loads(bodies[0])) == [_whole(r) for r in _RESULTS]


@pytest.mark.parametrize("ttl, idle, noted", [("5m", 200, []), ("5m", 400, [0, 4]), ("1h", 3500, []), ("1h", 3700, [0, 4])])
def test_a_route_with_markers_uses_the_marker_lifetime(wire_env, ttl, idle, noted):  # noqa: F811
    _configure(f"prompt_caching: {{cache_ttl: {ttl}, automatic_cache_lifetime_seconds: 10}}")
    _seed(wire_env, idle)
    agent = _agent(wire_env)
    assert agent._use_prompt_caching is True
    [request], _ = _run(wire_env, agent=agent)
    assert _noted(request) == noted


@pytest.mark.parametrize("value", ["0", "-600", "true", "soon", "'600'", "null", "[600]", ".nan", ".inf", "-.inf"])
def test_an_invalid_lifetime_counts_as_one_hour(wire_env, value):  # noqa: F811
    _configure(f"prompt_caching: {{automatic_cache_lifetime_seconds: {value}}}")
    noted = []
    for idle in (3500, 3700):
        _seed(wire_env, idle)
        [request], _ = _run(wire_env, agent=_agent(wire_env, route=_UNMARKED))
        noted.append(_noted(request))
    assert noted == [[], [0, 4]]


@pytest.mark.parametrize("before, after, caching, noted", [
    (_MARKED, _UNMARKED, "cache_ttl: 1h, automatic_cache_lifetime_seconds: 600", [0, 4]),
    (_UNMARKED, _MARKED, "cache_ttl: 1h, automatic_cache_lifetime_seconds: 600", []),
    (_MARKED, _UNMARKED, "cache_ttl: 5m", []),
    (_UNMARKED, _MARKED, "cache_ttl: 5m", [0, 4]),
])
def test_a_model_switch_uses_the_lifetime_of_the_new_route(wire_env, before, after, caching, noted):  # noqa: F811
    _configure(f"prompt_caching: {{{caching}}}")
    _seed(wire_env, 1800)
    agent = _agent(wire_env, route=before)
    agent.switch_model(after["model"], after["provider"], agent.api_key, agent.base_url, after["api_mode"])
    [request], _ = _run(wire_env, agent=agent)
    assert ("input" in request) is (after is _UNMARKED)
    assert _noted(request) == noted


def test_later_resumes_replay_the_notes_and_never_trim_them_again(wire_env):  # noqa: F811
    _seed(wire_env, _HOUR)
    [cold], _ = _run(wire_env)
    [warm], _ = _run(wire_env, "deploy again")
    assert _sent(warm)[:len(_sent(cold))] == _sent(cold)

    _age(wire_env, _HOUR)
    [second_cold], _ = _run(wire_env, "deploy once more")
    before, after = _results(warm), _results(second_cold)
    assert [n for n, text in enumerate(before) if _NOTE.search(text)] == [0, 4]
    # Two turns later round 5 has left the newest 8 messages; round 6 is still inside them.
    assert [n for n, text in enumerate(after) if _NOTE.search(text)] == [0, 4, 5]
    assert (after[0], after[4], after[6]) == (before[0], before[4], _whole(_RESULTS[6]))

    for n in (0, 4, 5):
        assert _recover(wire_env, after[n]) == _RESULTS[n]


@pytest.mark.parametrize("same_id", [True, False])
def test_a_note_lands_on_the_row_it_describes(wire_env, same_id):  # noqa: F811
    """Some providers reuse call ids, so two rounds can hold the same id and the same text."""
    _store(wire_env, [
        [("call_0" if same_id else f"call_{n}", "terminal", {"command": f"c{n}"},
          _big("same file") if n in (0, 4) else "small")] for n in range(5)])
    [first], _ = _run(wire_env)
    [second], _ = _run(wire_env, "go on")
    assert _noted(first) == [0]
    assert _sent(second)[:len(_sent(first))] == _sent(first)


@pytest.mark.parametrize("row_ids, noted, stored", [("none", [1], [2]), ("foreign", [1], [2]), ("own", [0, 1], [0, 2])])
def test_a_result_that_fits_two_stored_rows_stays_whole(wire_env, row_ids, noted, stored):  # noqa: F811
    """The live history lacks one of two equal rounds; only row ids tell which one it still has."""
    same = [("call_0", "terminal", {"command": "make"}, _big("same"))]
    _store(wire_env, [same, same, [("call_2", "read_file", {"path": "b"}, _big("other"))], *_small_rounds(3, 4)])
    _, _, db, sid = wire_env
    history = db.get_messages_as_conversation(sid, include_row_ids=row_ids != "none")
    del history[4:8]
    if row_ids == "foreign":
        for message in history:
            message["_row_id"] += 10_000
    assert _noted({"messages": _trim(wire_env, history=history)}) == noted
    results = [m["content"] for m in db.get_messages(sid) if m["role"] == "tool"]
    assert [n for n, text in enumerate(results) if _NOTE.search(text)] == stored


def test_the_rewrite_changes_only_the_trimmed_rows(wire_env):  # noqa: F811
    def hits():
        return {word: sorted((hit["timestamp"], hit["role"], hit["snippet"]) for hit in db.search_messages(word))
                for word in ("answer", "question", "old")}

    _seed(wire_env, _HOUR)
    _, _, db, sid = wire_env
    before, hits_before = _rows(wire_env), hits()
    assert all(hits_before.values())
    _run(wire_env)
    db.get_messages(sid, include_compacted=True)  # a content change clears display_order until the next display read
    after = _rows(wire_env)
    results = [row_id for row_id, row in before.items() if row["role"] == "tool"]
    changed = {
        row_id: {k for k in row if row[k] != after[row_id][k]} for row_id, row in before.items() if row != after[row_id]}
    assert changed == dict.fromkeys(
        (results[0], results[4]), {"content", "api_content", "display_kind", "display_identity", "display_metadata"})

    # Besides the question and answer of this turn, the only new rows are the two originals.
    kept = [row for row_id, row in after.items() if row_id not in before and not row["active"]]
    own = {"id", "active", "compacted", "display_order"}
    assert [{k: v for k, v in row.items() if k not in own} for row in kept] == [
        {k: v for k, v in before[row_id].items() if k not in own} for row_id in (results[0], results[4])]
    assert len(after) == len(before) + 4
    assert hits() == hits_before
    assert db.get_session(sid)["message_count"] == len(before) + 2


def test_the_chat_history_looks_the_same_after_a_trim(wire_env):  # noqa: F811
    _seed(wire_env, _HOUR)
    before = _shown(wire_env)
    [request], _ = _run(wire_env)
    assert _noted(request) == [0, 4]
    assert [shown[:-2] for shown in _shown(wire_env)] == before


def test_an_original_shows_once_when_a_copy_was_archived_before(wire_env):  # noqa: F811
    """A pressure prune archives the whole chat and stores it again."""
    _seed(wire_env, _HOUR)
    _, _, db, sid = wire_env
    db.archive_and_compact(sid, db.get_messages(sid))
    before = _shown(wire_env)
    assert _noted({"messages": _trim(wire_env)}) == [0, 4]
    assert _shown(wire_env) == before


def test_an_original_shows_once_when_the_parent_session_has_it_too(wire_env):  # noqa: F811
    _seed(wire_env, _HOUR)
    _, _, db, sid = wire_env
    db.end_session(sid, "compression")
    db.create_session("sess-child", source="cli", parent_session_id=sid)
    db.replace_messages("sess-child", db.get_messages(sid))

    def shown():
        return [m for m in db.get_resume_conversations("sess-child")[1] if m.get("display_kind") != "hidden"]

    before = shown()
    assert _noted({"messages": _trim(wire_env, "sess-child")}) == [0, 4]
    assert shown() == before


@pytest.mark.parametrize("undone", [4, 6])
@pytest.mark.parametrize("way", ["undo", "retry"])
def test_an_undo_hides_its_own_turns_and_no_earlier_original(wire_env, way, undone):  # noqa: F811
    """Round 4 was trimmed and round 6 was not; the original of round 0 has to survive both."""
    _seed(wire_env, _HOUR)
    _, _, db, sid = wire_env
    shown = _shown(wire_env)
    trimmed = {"messages": _trim(wire_env)}
    assert _noted(trimmed) == [0, 4]
    if way == "undo":
        db.rewind_user_turn(sid, undone)
    else:
        db.replace_messages(sid, db.get_messages_as_conversation(sid)[:4 * undone], active_only=True)

    assert [_roles_and_texts(messages) for messages in _shown(wire_env)] == [
        _roles_and_texts(messages[:4 * undone]) for messages in shown]
    assert len(db.search_messages('"old skill"')) == (undone > 4)
    assert not db.search_messages('"recent 2"') and not db.search_messages('"question 6"')
    for n in (0, 4)[:1 if undone == 4 else 2]:
        assert _recover(wire_env, _results(trimmed)[n]) == _RESULTS[n]


def _roles_and_texts(messages) -> list:
    return [(m["role"], m["content"]) for m in messages]


def test_a_restored_turn_shows_its_original_again(wire_env):  # noqa: F811
    _seed(wire_env, _HOUR)
    _, _, db, sid = wire_env
    trimmed = _trim(wire_env)
    before = _shown(wire_env)
    db.rewind_user_turn(sid, 4)
    db.restore_rewound(sid, next(row_id for row_id, row in _rows(wire_env).items() if row["content"] == "question 4"))
    assert _shown(wire_env) == before
    assert _recover(wire_env, _results({"messages": trimmed})[4]) == _RESULTS[4]


@pytest.mark.parametrize("exporter", ["single", "lineage", "all"])
@pytest.mark.parametrize("archive", [False, True])
def test_export_import_materializes_trimmed_results(wire_env, tmp_path, exporter, archive):
    from hermes_state import SessionDB

    _, _, db, sid = wire_env
    colored = "\x1b[33mtool output\x1b[0m " * 1000
    _store(wire_env, [[("colored", "terminal", {}, colored)], *_small_rounds(0, 4)])
    assert _noted({"messages": _trim(wire_env)}) == [0]
    db.append_message(sid, "user", "undone text")
    db.rewind_user_turn(sid, -1)
    if archive:
        db.archive_and_compact(sid, [{"role": "user", "content": "summary", "_compressed_summary": True}])
    exported = {
        "single": lambda: db.export_session(sid),
        "lineage": lambda: db.export_session_lineage(sid),
        "all": lambda: next(s for s in db.export_all() if s["id"] == sid),
    }[exporter]()
    target = SessionDB(tmp_path / "restore.db")
    try:
        target.create_session("unrelated", "cli")
        target.append_message("unrelated", "assistant", "not part of the import")
        target.import_sessions([json.loads(json.dumps(exported))])
        assert db.delete_session(sid)
        restored = target.get_messages(sid, include_compacted=True)
        [tool] = [m for m in restored if m["tool_call_id"] == "colored"]
        assert (tool["content"], tool["api_content"]) == (colored, _whole(colored))
        assert not (tool.get("display_metadata") or {}).get("trimmed_original")
        if archive:
            assert not any(m["role"] == "tool" for m in target.get_messages_as_conversation(sid))
            assert not tool["active"]
        reexport = target.export_session(sid)
        [roundtrip] = [m for m in reexport["messages"] if m["tool_call_id"] == "colored"]
        assert (roundtrip["content"], roundtrip["api_content"]) == (colored, _whole(colored))
        assert bool(roundtrip["active"]) is not archive
        assert not any(m["content"] == "undone text" for m in restored)
    finally:
        target.close()


@pytest.mark.parametrize("local", ["complete", "note_without_original", "sidecar_lost"])
def test_adoption_retires_the_donor_only_when_every_exact_result_arrived(wire_env, tmp_path, local):
    from hermes_state import SessionDB

    _, _, db, sid = wire_env
    _seed(wire_env, _HOUR)
    assert _trim(wire_env)
    target = SessionDB(tmp_path / "profile.db")
    try:
        if local == "note_without_original":  # what an import made before the fix stored
            target.create_session(sid, "cli")
            target.replace_messages(sid, db.get_messages(sid))
        else:
            target.import_sessions([db.export_session(sid)])
        if local == "sidecar_lost":
            target._execute_write(lambda conn: conn.execute(
                "UPDATE messages SET api_content = NULL WHERE role = 'tool'"))
        assert len(target.get_messages(sid)) == len(db.get_messages(sid))
        result = target.adopt_session_lineage_from(db, sid)
        assert result["adopted"] and result["donor_retired"] is (local == "complete")
        assert bool(db.get_session(sid)["archived"]) is (local == "complete")
    finally:
        target.close()


def test_a_trim_pointer_cannot_display_another_sessions_kept_row(wire_env):
    _, _, db, sid = wire_env
    _seed(wire_env, _HOUR)
    assert _trim(wire_env)
    note = next(m for m in db.get_messages(sid) if m.get("display_kind") == "hidden")
    db.create_session("unrelated", "cli")
    db.replace_messages("unrelated", [note])  # simulates an old import with a colliding row id
    [row] = db.get_messages("unrelated", include_compacted=True)
    assert row["display_kind"] == "hidden" and row["content"] == note["content"]
    assert json.loads(session_search(db=db, session_id="unrelated",
                                      around_message_id=note["display_metadata"]["trimmed_original"]))["success"] is False


@pytest.mark.parametrize("later", ["compacted", "rotated"])
def test_a_note_still_recovers_after_a_full_compaction(wire_env, later):  # noqa: F811
    _seed(wire_env, _HOUR)
    _, _, db, sid = wire_env
    trimmed = {"messages": _trim(wire_env)}
    assert _noted(trimmed) == [0, 4]
    current = sid
    if later == "compacted":
        stored = db.get_messages(sid)
        summary = {"role": "user", "content": "summary of the chat", "_compressed_summary": True}
        db.archive_and_compact(sid, [summary, *stored[-4:]], tail_count=4, watermark=stored[-1]["id"])
    else:
        current = "sess-child"
        db.end_session(sid, "compression")
        db.create_session(current, source="cli", parent_session_id=sid)
    for n in (0, 4):
        assert _recover(wire_env, _results(trimmed)[n], current) == _RESULTS[n]


def test_a_note_recovers_terminal_colors_exactly(wire_env):  # noqa: F811
    colored = "\x1b[31mred\x1b[0m " * 1500
    _store(wire_env, [[("call_0", "terminal", {"command": "make"}, colored)], *_small_rounds(1, 4)])
    trimmed = {"messages": _trim(wire_env)}
    assert _noted(trimmed) == [0]
    assert _recover(wire_env, _results(trimmed)[0]) == colored
    _, _, db, sid = wire_env
    db.archive_and_compact(sid, [{"role": "user", "content": "summary", "_compressed_summary": True}])
    assert _recover(wire_env, _results(trimmed)[0]) == colored


def _around_send_writes(monkeypatch, db, around) -> list:
    """Store every send time inside ``around()``; returns how long each attempt took."""
    write, took = db.record_model_send, []

    def wrapped(*args):
        with around():
            started = time.monotonic()
            try:
                return write(*args)
            finally:
                took.append(time.monotonic() - started)

    monkeypatch.setattr(db, "record_model_send", wrapped)
    return took


@contextmanager
def _held(db, by: str):
    """Keep the store busy, for 5 seconds at most so that a writer without a limit also ends."""
    held, done = threading.Event(), threading.Event()

    def hold():
        if by == "another connection":
            other = sqlite3.connect(db.db_path, isolation_level=None)
            other.execute("BEGIN IMMEDIATE")
            held.set()
            done.wait(5)
            other.close()
        else:
            with db._lock:
                held.set()
                done.wait(5)

    thread = threading.Thread(target=hold)
    thread.start()
    assert held.wait(10)
    try:
        yield
    finally:
        done.set()
        thread.join()


def _refuse_send_times(env) -> None:
    _sql(env, "CREATE TRIGGER refuse_send BEFORE UPDATE ON sessions WHEN NEW.last_model_send_at IS NOT NULL "
              "BEGIN SELECT RAISE(ABORT, 'send time storage unavailable'); END")


def _send_warnings(caplog) -> list:
    return [r for r in caplog.records if r.name == "agent.turn_usage_metrics" and r.levelname == "WARNING"]


@pytest.mark.parametrize("storage", ["refused", "read-only", "closed", "corrupt"])
def test_a_send_time_that_cannot_be_stored_never_stops_the_request(wire_env, monkeypatch, storage):
    _seed(wire_env, 10)
    db = wire_env[2]
    if storage == "refused":
        _refuse_send_times(wire_env)

    @contextmanager
    def broken():
        if storage == "read-only":
            db._conn.execute("PRAGMA query_only = ON")
        elif storage == "closed":
            db.close()
        elif storage == "corrupt":
            db._db_corrupt = True
        try:
            yield
        finally:
            db._db_corrupt = False
            if storage == "read-only":
                db._conn.execute("PRAGMA query_only = OFF")

    tried = _around_send_writes(monkeypatch, db, broken)
    requests, result = _run(wire_env, replies=[_tc_resp("read_file", '{"path": "/nonexistent"}')])
    assert len(tried) == len(requests) == 2 and result["final_response"] == "done"


@pytest.mark.parametrize("holder", ["another connection", "a thread of this process"])
def test_a_busy_store_delays_the_request_only_briefly(wire_env, monkeypatch, holder):
    _seed(wire_env, 10)
    db = wire_env[2]
    took = _around_send_writes(monkeypatch, db, lambda: _held(db, holder))
    requests, result = _run(wire_env)
    assert len(requests) == 1 and result["final_response"] == "done"
    assert len(took) == 1 and took[0] < 2
    # The short patience belongs to that write alone: the next ordinary write still outwaits the holder.
    with _held(db, "another connection"):
        db.append_message(wire_env[3], "user", "after the busy spell")
    assert db.get_messages(wire_env[3])[-1]["content"] == "after the busy spell"


def test_each_storage_outage_is_reported_once(wire_env, caplog):
    _seed(wire_env, 10)
    agent = _agent(wire_env)
    for outage in (1, 2):
        _refuse_send_times(wire_env)
        assert len(_run(wire_env, agent=agent)[0]) == len(_run(wire_env, agent=agent)[0]) == 1
        assert len(_send_warnings(caplog)) == outage
        _sql(wire_env, "DROP TRIGGER refuse_send")
        _run(wire_env, agent=agent)
    assert len(_send_warnings(caplog)) == 2


@pytest.mark.parametrize("config", [
    "compression: {trim_after_cache_expiry: false}", "compression: {enabled: false}", "prompt_caching: {cache_ttl: false}",
])
def test_no_send_time_is_stored_while_trimming_is_off(wire_env, config):
    """Switched on later, the unknown send time leaves the decision to the times of the stored messages."""
    _, _, db, sid = wire_env
    _configure(config)
    _seed(wire_env, 2 * _HOUR)
    requests, _ = _run(wire_env)
    assert len(requests) == 1 and db.last_model_send_at(sid) is None

    _configure("")
    _assert_untouched(wire_env)
    assert db.last_model_send_at(sid) is not None
    _sql(wire_env, "UPDATE sessions SET last_model_send_at = NULL")
    _age(wire_env, 2 * _HOUR)
    [cold], _ = _run(wire_env)
    assert {0, 4} <= set(_noted(cold))


def test_a_send_that_was_not_stored_keeps_the_chat_warm_in_this_process(wire_env, monkeypatch):
    _, _, db, sid = wire_env
    _seed(wire_env, 2 * _HOUR)
    agent = _agent(wire_env)
    _run(wire_env, agent=agent)
    _refuse_send_times(wire_env)
    [sent], _ = _run(wire_env, "more", agent=agent)
    before = _noted(sent)

    # Messages can carry an older time than their request, so only the send itself shows the cache is warm.
    def look_cold():
        _sql(wire_env, "UPDATE messages SET timestamp = timestamp - ?", 3 * _HOUR)
        _sql(wire_env, "UPDATE sessions SET last_model_send_at = NULL")

    look_cold()
    [warm], _ = _run(wire_env, "still there?", agent=agent)
    assert _noted(warm) == before and len(_results(warm)) == len(_RESULTS)
    assert db.last_model_send_at(sid) is None

    look_cold()
    other = (*wire_env[:3], "sess-other")
    _seed(other, 2 * _HOUR)
    agent.session_id = "sess-other"
    [elsewhere], _ = _run(other, agent=agent)
    assert _noted(elsewhere) == [0, 4]  # the send belonged to the first chat
    agent.session_id = sid

    _pass_time(monkeypatch, 2 * _HOUR)
    [cold], _ = _run(wire_env, "much later", agent=agent)
    assert len(_noted(cold)) > len(before)


@pytest.mark.parametrize("stored", [True, False])
def test_a_request_cancelled_while_its_send_time_is_stored_is_not_sent(wire_env, monkeypatch, stored):
    from agent.turn_usage_metrics import model_send_scope, record_model_send

    _seed(wire_env, 10)
    _, _, db, sid = wire_env
    agent, cancelled = _agent(wire_env), []
    if not stored:
        _refuse_send_times(wire_env)

    @contextmanager
    def stop_meanwhile():
        try:
            yield
        finally:
            cancelled.append(True)

    _around_send_writes(monkeypatch, db, stop_meanwhile)
    with model_send_scope(agent, lambda: bool(cancelled))(), pytest.raises(InterruptedError):
        record_model_send(agent)
    assert cancelled


def test_a_chat_whose_row_could_not_be_created_yet_still_reaches_the_provider(wire_env, monkeypatch):
    """Row creation is retried on a later turn, so a locked store must not block this one."""
    db = wire_env[2]
    agent = _agent(wire_env)
    agent.session_id = "row-not-created"

    def locked(*_args, **_kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(db, "create_session", locked)
    requests, result = _run(wire_env, agent=agent)
    assert db.get_session("row-not-created") is None
    assert len(requests) == 1 and result["final_response"] == "done"


def test_future_send_watermark_keeps_old_history_warm(wire_env):
    _seed(wire_env, 2 * _HOUR)
    _sql(wire_env, "UPDATE sessions SET last_model_send_at = ?", time.time() + _HOUR)
    _assert_untouched(wire_env)


def test_retired_request_cannot_stamp_a_successor_in_the_same_store(wire_env):
    from agent.turn_usage_metrics import model_send_scope, record_model_send

    _, _, db, sid = wire_env
    db.create_session("successor", "cli")
    agent = _agent(wire_env)
    scope = model_send_scope(agent, lambda: False)
    agent.session_id = "successor"
    with scope(), pytest.raises(InterruptedError):
        record_model_send(agent)
    assert db.last_model_send_at(sid) is None and db.last_model_send_at("successor") is None


@pytest.mark.parametrize("name", ["todo", "todo_list"])
def test_cold_trim_keeps_latest_paired_todo_revision(wire_env, name):
    def snapshot(revision):
        return {"revision": revision, "todos": [
            {"id": str(i), "status": "pending", "content": f"revision {revision}: " + "x" * 2000}
            for i in range(5)]}

    newest = snapshot(4)
    _store(wire_env, [
        [("old-todo", name, {}, json.dumps(snapshot(2)))],
        [("latest-todo", name, {}, json.dumps(newest)),
         ("decoy", name, {}, json.dumps(snapshot(700)))],
        [("file", "read_file", {}, _big("file"))], *_small_rounds(0, 4),
    ])
    _, _, db, sid = wire_env
    _sql(wire_env, "UPDATE messages SET tool_calls = json_remove(tool_calls, '$[1]') "
         "WHERE tool_calls LIKE '%decoy%'")
    [request], _ = _run(wire_env)
    assert _noted(request) == [2]  # alternation repair drops the unpaired result from the wire
    assert _results(request)[:2] == [_whole(json.dumps(snapshot(2))), _whole(json.dumps(newest))]
    fresh = _agent(wire_env)
    fresh._hydrate_todo_store(db.get_messages_as_conversation(sid))
    assert fresh._todo_store.snapshot() == newest


def test_cold_trim_shortens_a_successful_result_that_printed_a_traceback(wire_env):
    printed = json.dumps({"exit_code": 0, "error": None,
                          "output": "Traceback (most recent call last):\n" + _big("old log")})
    _store(wire_env, [[("log", "terminal", {}, printed)], *_small_rounds(0, 4)])
    [request], _ = _run(wire_env)
    assert _noted(request) == [0]
    assert _recover(wire_env, _results(request)[0]) == printed


def test_insights_ignores_trim_storage_rows(wire_env):
    from agent.insights import InsightsEngine

    _seed(wire_env, _HOUR)
    _, _, db, sid = wire_env
    engine = InsightsEngine(db)

    def reports():
        found = [engine.generate(source=source) for source in (None, "cli")]
        return [{key: value for key, value in report.items() if key != "generated_at"} for report in found]

    before = reports()
    assert _noted({"messages": _trim(wire_env)}) == [0, 4]
    assert reports() == before
    db.rewind_user_turn(sid, 4)
    assert [(report["overview"]["tool_messages"], report["tools"]) for report in reports()] == [
        (report["overview"]["tool_messages"], report["tools"]) for report in before]


def test_searches_and_windows_return_the_same_text_after_a_trim(wire_env):  # noqa: F811
    _seed(wire_env, _HOUR)
    _, _, db, sid = wire_env
    question = db.get_messages(sid)[0]["id"]

    def texts():
        found = [json.loads(session_search(db=db, current_session_id="another", detail="full", **query)) for query in (
            {"query": "answer"}, {"query": "old", "role_filter": "tool"},
            {"session_id": sid, "around_message_id": question})]
        return [
            [_roles_and_texts(part.get(key) or []) for part in (answer, *answer.get("results", []))
             for key in ("bookend_start", "messages", "bookend_end")] for answer in found]

    before = texts()
    assert all(any(parts) for parts in before)
    assert _noted({"messages": _trim(wire_env)}) == [0, 4]
    assert texts() == before


def test_a_trimmed_file_can_be_read_again(wire_env, monkeypatch, tmp_path):  # noqa: F811
    source = tmp_path / "notes.txt"
    source.write_text("\n".join(f"line {n} of the file" for n in range(900)), encoding="utf-8")
    read = _tc_resp("read_file", json.dumps({"path": str(source), "limit": 900}))
    _, _, db, sid = wire_env
    db.create_session(sid, source="cli")
    agent = _agent(wire_env)
    _run(wire_env, "read it", agent=agent, history=[], replies=[read])
    for prompt in ("one", "two", "three"):
        _run(wire_env, prompt, agent=agent)
    _pass_time(monkeypatch, _HOUR)

    (first, second), _ = _run(wire_env, "read it again", agent=agent, replies=[read])
    assert _NOTE.search(_results(first)[0])
    assert "line 899 of the file" in _results(second)[-1]


def _assert_untouched(env, **kwargs) -> None:
    _, _, db, sid = env
    before = [m["id"] for m in db.get_messages(sid)]
    [request], result = _run(env, **kwargs)
    assert _results(request) == [_whole(r) for r in _RESULTS]
    assert [m["id"] for m in db.get_messages(sid)][:len(before)] == before
    return result


@pytest.mark.parametrize("breakage", ["trim raises", "store cannot trim", "compression in progress"])
def test_a_failed_commit_sends_the_originals(wire_env, monkeypatch, breakage):  # noqa: F811
    _, _, db, sid = wire_env
    _seed(wire_env, _HOUR)
    reached = []

    def fail(*_args, **_kwargs):
        reached.append(True)
        raise RuntimeError("disk full")

    if breakage == "compression in progress":
        assert db.try_acquire_compression_lock(sid, "other-process")
        acquire = db.try_acquire_compression_lock

        def refused(*args, **kwargs):
            reached.append(not acquire(*args, **kwargs))
            return not reached[-1]

        monkeypatch.setattr(db, "try_acquire_compression_lock", refused)
    else:
        monkeypatch.setattr(db, "trim_tool_results", fail if breakage == "trim raises" else None)
    _assert_untouched(wire_env)
    assert reached == ([] if breakage == "store cannot trim" else [True])


@pytest.mark.parametrize("write", ["INSERT", "UPDATE"])
def test_an_error_on_the_last_row_changes_no_row(wire_env, monkeypatch, write):  # noqa: F811
    _seed(wire_env, _HOUR)
    _sql(wire_env, f"CREATE TRIGGER full_disk BEFORE {write} ON messages WHEN new.tool_call_id = 'call_4' "
                   "BEGIN SELECT RAISE(ABORT, 'disk full'); END")
    before = _rows(wire_env)
    errors = _failed_commits(monkeypatch, wire_env[2])
    _assert_untouched(wire_env)
    assert [str(error) for error in errors] == ["disk full"]
    after = _rows(wire_env)
    assert {key: after[key] for key in before} == before
    assert all(row["compacted"] not in (-1, 2) for row in after.values())
    assert wire_env[2].get_compression_lock_holder(wire_env[3]) is None


def _before_the_commit(monkeypatch, env, statement: str, *params) -> list:
    """Let another process write once, after the trim has read the stored chat. Returns whether it did."""
    from hermes_state import SessionDB
    _, _, db, sid = env
    read, reached = db.get_messages, []

    def read_then_write(*args, **kwargs):
        found = read(*args, **kwargs)
        if not reached and db.get_compression_lock_holder(sid):
            reached.append(True)
            with SessionDB(db.db_path) as concurrent:
                concurrent._execute_write(lambda conn: conn.execute(statement, params))
        return found

    monkeypatch.setattr(db, "get_messages", read_then_write)
    return reached


def _failed_commits(monkeypatch, db) -> list:
    """The errors with which the store refuses the trims from here on."""
    commit, errors = db.trim_tool_results, []

    def wrapped(*args, **kwargs):
        try:
            return commit(*args, **kwargs)
        except Exception as exc:
            errors.append(exc)
            raise

    monkeypatch.setattr(db, "trim_tool_results", wrapped)
    return errors


@pytest.mark.parametrize("statement", [
    "UPDATE messages SET active = 0 WHERE tool_call_id = 'call_4'",
    "UPDATE messages SET content = content || ' more' WHERE tool_call_id = 'call_4' AND role = 'tool'",
    "UPDATE compression_locks SET holder = 'another process'",
    "UPDATE compression_locks SET expires_at = 1",
], ids=["turn undone", "text changed", "lock taken", "lock expired"])
def test_a_trim_that_was_overtaken_changes_nothing(wire_env, monkeypatch, statement):  # noqa: F811
    _seed(wire_env, _HOUR)
    before = _rows(wire_env)
    errors = _failed_commits(monkeypatch, wire_env[2])
    reached = _before_the_commit(monkeypatch, wire_env, statement)
    [request], _ = _run(wire_env)
    assert reached and len(errors) == 1
    assert _results(request) == [_whole(r) for r in _RESULTS]
    after = _rows(wire_env)
    results = [row_id for row_id, row in before.items() if row["role"] == "tool"]
    assert after[results[0]] == before[results[0]] and not _NOTE.search(after[results[4]]["content"])
    assert before.keys() <= after.keys() and all(row["compacted"] not in (-1, 2) for row in after.values())


def test_a_message_stored_during_the_trim_stays_live(wire_env, monkeypatch):  # noqa: F811
    _seed(wire_env, _HOUR)
    _, _, db, sid = wire_env
    before = _rows(wire_env)
    reached = _before_the_commit(
        monkeypatch, wire_env, "INSERT INTO messages (session_id, role, content, timestamp) VALUES (?, 'user', ?, ?)",
        sid, "from elsewhere", time.time())
    ids = [m["id"] for m in db.get_messages(sid)]
    assert _noted({"messages": _trim(wire_env)}) == [0, 4] and reached
    stored = db.get_messages(sid)
    assert [m["id"] for m in stored[:-1]] == ids and stored[-1]["content"] == "from elsewhere"
    after = _rows(wire_env)
    assert all(after[row_id] == row for row_id, row in before.items()
               if row["role"] != "tool" or row["tool_call_id"] not in {"call_0", "call_4"})


def test_a_stored_result_with_other_text_is_left_alone(wire_env):  # noqa: F811
    _seed(wire_env, _HOUR)
    history = wire_env[2].get_messages_as_conversation(wire_env[3])
    _sql(wire_env, "UPDATE messages SET content = content || ' altered' WHERE role = 'tool'")
    _assert_untouched(wire_env, history=history)


def test_live_messages_keep_naming_their_stored_rows(wire_env):  # noqa: F811
    _seed(wire_env, _HOUR)
    _, _, db, sid = wire_env
    history = db.get_messages_as_conversation(sid, include_row_ids=True)
    [request], result = _run(wire_env, history=history)
    assert _noted(request) == [0, 4]
    named = {m["_row_id"]: (m["role"], m["content"]) for m in result["messages"] if "_row_id" in m}
    assert len(named) >= len(history)
    assert named.items() <= {m["id"]: (m["role"], m["content"]) for m in db.get_messages(sid)}.items()


def test_answers_and_failures_stay_whole(wire_env):  # noqa: F811
    kept = [
        ("clarify", json.dumps({"question": "Spec?", "choices_offered": None, "user_response": "my spec " * 1500})),
        ("terminal", json.dumps({"status": "timeout", "output": _big("cut off")})),
        ("delegate_agent", json.dumps({"results": [{"status": "failed", "summary": _big("child")}]})),
    ]
    printed = json.dumps({"output": '{"status": "error"}' + _big("log"), "exit_code": 0})
    _store(wire_env, [
        *([(f"call_{n}", tool, {}, result)] for n, (tool, result) in enumerate([*kept, ("terminal", printed)])),
        *_small_rounds(4, 3)])
    trimmed = {"messages": _trim(wire_env)}
    assert _noted(trimmed) == [3]
    assert _results(trimmed)[:3] == [result for _, result in kept]


def test_delayed_delivery_stays_warm_after_the_sending_process_dies(wire_env, monkeypatch, tmp_path):
    import io
    import subprocess
    import sys
    from threading import Event
    from hermes_state import SessionDB

    _configure("prompt_caching: {cache_ttl: 5m}")
    _, handler, db, sid = wire_env
    url = _agent(wire_env).base_url
    _seed(wire_env, 280)
    now = time.time()
    received, release = Event(), Event()
    respond = handler.do_POST
    first = []

    def block_delayed_delivery(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        request = json.loads(body)
        if any(m.get("role") == "user" and "delayed delivery" in str(m.get("content"))
               for m in request.get("messages", ())):
            first.append(request)
            received.set()
            release.wait(45)
            return
        self.rfile = io.BytesIO(body)
        respond(self)

    code = '''
import sys
from pathlib import Path
from hermes_constants import get_hermes_home
assert get_hermes_home().resolve() != Path('/root/.hermes')
import agent.cold_cache_trim, hermes_state
assert all(Path(m.__file__).resolve().is_relative_to(Path.cwd()) for m in (agent.cold_cache_trim, hermes_state))
from run_agent import AIAgent
from tests.agent.test_cold_cache_trim import _MARKED
from unittest.mock import patch
path, sid, url, sent, event = sys.argv[1:]
with patch('time.time', return_value=float(sent)):
    db = hermes_state.SessionDB(Path(path))
    agent = AIAgent(**_MARKED, api_key='test-key', base_url=url, enabled_toolsets=[],
                     quiet_mode=True, skip_context_files=True, skip_memory=True,
                     platform='cli', session_db=db, session_id=sid)
    agent.valid_tool_names = {'read_file', 'session_search'}
    agent.run_conversation('delayed delivery', conversation_history=db.get_messages_as_conversation(sid),
                           persist_user_timestamp=float(event), task_id='t')
'''
    with monkeypatch.context() as patched, (tmp_path / "child.log").open("w+") as log:
        patched.setattr(handler, "do_POST", block_delayed_delivery)
        with subprocess.Popen([sys.executable, "-c", code, str(db.db_path), sid, url,
                               str(now), str(now - 275)], stdout=log, stderr=log) as child:
            try:
                if not received.wait(30):
                    log.seek(0)
                    pytest.fail(log.read())
            finally:
                if child.poll() is None:
                    child.kill()
                child.wait(timeout=10)
                release.set()
    assert _noted(first[0]) == []
    fresh = SessionDB(db.db_path)
    try:
        assert fresh.get_messages(sid)[-1]["content"] == "delayed delivery"
        for elapsed, cold in [(30, False), (331, True)]:
            with monkeypatch.context() as clock:
                clock.setattr(time, "time", lambda: now + elapsed)
                agent = _agent(wire_env)
                agent._session_db = fresh
                [request], _ = _run((wire_env[0], handler, fresh, sid), "resume", agent=agent)
                assert bool(_noted(request)) is cold
    finally:
        fresh.close()


def test_a_request_that_died_without_a_reply_counts_as_sent(wire_env, monkeypatch):  # noqa: F811
    """The process was killed while its first request ran, so the newest stored row is the user message."""
    _store(wire_env, [
        *([(f"call_{n}", "read_file", {"path": f"f{n}"}, _big(f"file {n}"))] for n in range(5)),
        [("call_5", "read_file", {"path": "f5"}, _big("file 5")), ("call_6", "read_file", {"path": "f6"}, "small")]])
    _, handler, db, sid = wire_env
    respond, newest = handler.do_POST, []

    def note_newest_row(self):
        newest.append(max(_rows(wire_env)))
        respond(self)

    with monkeypatch.context() as patched:
        patched.setattr(handler, "do_POST", note_newest_row)
        [first], _ = _run(wire_env)
    _sql(wire_env, "DELETE FROM messages WHERE id > ?", newest[-1])
    assert db.get_messages(sid)[-1]["role"] == "user"

    [second], _ = _run(wire_env, "go on")
    assert _noted(first) and _results(second) == _results(first)


def test_a_stored_message_of_this_turn_does_not_count_as_sent(wire_env):  # noqa: F811
    """Closing the CLI can store a typed message before its turn starts."""
    _seed(wire_env, _HOUR)
    _, _, db, sid = wire_env
    history, agent = db.get_messages_as_conversation(sid), _agent(wire_env)
    typed = {"role": "user", "content": "continue with deploy", "timestamp": time.time()}
    agent._pending_cli_user_message = typed
    agent._flush_messages_to_session_db([typed])
    assert db.get_messages(sid)[-1]["content"] == typed["content"]
    [request], _ = _run(wire_env, agent=agent, history=history)
    assert _noted(request) == [0, 4]


def test_an_agent_built_from_a_toolset_can_trim(wire_env):  # noqa: F811
    """The other tests set the tool names by hand."""
    _seed(wire_env, 2 * _HOUR)
    agent = wire_env[0](**_UNMARKED, enabled_toolsets=["file", "session_search"])
    built = type(agent)(
        **_UNMARKED, enabled_toolsets=["file", "session_search"], base_url=agent.base_url, api_key="test-key",
        quiet_mode=True, skip_context_files=True, skip_memory=True, platform="cli", session_db=wire_env[2],
        session_id=wire_env[3])
    [request], _ = _run(wire_env, agent=built)
    assert _noted(request) == [0, 4]


@_ROUTES
@pytest.mark.parametrize("config", [
    "compression: {trim_after_cache_expiry: false}", "compression: {enabled: false}", "prompt_caching: {cache_ttl: false}",
])
def test_switched_off(wire_env, config, route):  # noqa: F811
    _configure(config)
    _seed(wire_env, 2 * _HOUR)
    _assert_untouched(wire_env, agent=_agent(wire_env, route=route))


def test_a_codex_app_server_chat_keeps_its_stored_results(wire_env):  # noqa: F811
    """That runtime is sent only the new message, so a trim would shorten the store and no request."""
    _seed(wire_env, 2 * _HOUR)
    agent = _agent(wire_env, route={"provider": "openai-codex", "api_mode": "codex_app_server", "model": "gpt-5.5"})
    agent._codex_session = SimpleNamespace(run_turn=lambda user_input: _make_turn())
    _, _, db, sid = wire_env
    result = agent.run_conversation(
        "continue with deploy", conversation_history=db.get_messages_as_conversation(sid), task_id="t")
    assert result["final_response"] == "CODEX_ASSISTANT"
    assert [m["content"] for m in db.get_messages(sid) if m["role"] == "tool"] == _RESULTS


def test_no_trim_when_the_model_cannot_recover_the_text(wire_env):  # noqa: F811
    _seed(wire_env, _HOUR)
    _assert_untouched(wire_env, agent=_agent(wire_env, tools=["read_file"]))


@pytest.mark.parametrize("reply_time", [0, 4e9])
def test_no_trim_when_the_last_reply_time_is_unknown(wire_env, reply_time):  # noqa: F811
    _seed(wire_env, _HOUR)
    _sql(wire_env, "UPDATE messages SET timestamp = ? WHERE role = 'assistant'", reply_time)
    _assert_untouched(wire_env)


def test_an_interrupted_turn_continues_with_what_it_already_sent(wire_env):  # noqa: F811
    _seed(wire_env, _HOUR)
    _sql(wire_env, "DELETE FROM messages WHERE id = (SELECT MAX(id) FROM messages)")
    _assert_untouched(wire_env, prompt="", continue_interrupted_turn=True)


def _cases(section: str):
    return pytest.mark.parametrize("case", _TABLE[section], ids=lambda case: case["name"])


@_cases("expiry")
def test_expiry_contract(case):
    from agent.cold_cache_trim import cache_expired, cache_lifetime
    assert cache_expired(cache_lifetime(case.get("ttl"), case.get("automatic")), case["idle"]) is case["expect"]


@_cases("failures")
def test_failure_contract(case):
    from agent.cold_cache_trim import reports_failure
    assert reports_failure(case["text"]) is case["expect"]


@_cases("selection")
def test_selection_contract(case):
    from agent.cold_cache_trim import Row, select
    rows = [
        Row(r["role"], r.get("tool", ""), r.get("skill", ""), r.get("head", "") + "x" * r["fill"] + r.get("tail", ""))
        for r in case["rows"]]
    assert select(rows + [Row("user", "", "", "ok")] * case["padding"], set(case["protected"])) == case["expect"]


@_cases("savings")
def test_savings_contract(case):
    from agent.cold_cache_trim import worth_committing
    assert worth_committing(case["saved"]) is case["expect"]


@_cases("notes")
def test_note_contract(case):
    from agent.cold_cache_trim import note
    assert note(case["tool"], case["skill"], case["chars"], case["session_id"], case["message_id"]) == case["expect"]
