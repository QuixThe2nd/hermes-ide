"""Old tool results become recoverable notes once the provider prompt cache has expired.

Every turn runs through ``AIAgent.run_conversation`` against a mock provider and a real SessionDB. The
decision table is shared with the Go contract (internal/coldtrim/testdata/trim_cases.json).
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.agent.test_api_content_sidecar import _chat_requests, _tc_resp, _text_resp, wire_env  # noqa: F401
from tests.agent.test_codex_app_server_persist import _make_turn
from tools.session_search_tool import session_search

_TABLE = json.loads(
    (Path(__file__).resolve().parents[2] / "internal/coldtrim/testdata/trim_cases.json").read_text(encoding="utf-8"))
_NOTE = re.compile(r"session_search\(session_id='([^']+)', around_message_id=(\d+), window=1\)")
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
    """Store a finished chat whose last reply is ``idle`` seconds old."""
    _, _, db, sid = env
    rows: list = []
    for n, (tool, args, result) in enumerate(_ROUNDS):
        call = {"id": f"call_{n}", "type": "function", "function": {"name": tool, "arguments": json.dumps(args)}}
        rows += [
            {"role": "user", "content": f"question {n}", "platform_message_id": f"p{n}"},
            {"role": "assistant", "content": "", "tool_calls": [call], "reasoning": "why", "finish_reason": "tool_calls"},
            {"role": "tool", "content": result, "tool_call_id": f"call_{n}", "tool_name": tool,
             "api_content": f"{result}\n\nmachine note"},
            {"role": "assistant", "content": f"answer {n}", "token_count": n},
        ]
    last_reply = time.time() - idle
    for back, row in enumerate(reversed(rows)):
        row["timestamp"] = last_reply - back
    db.create_session(sid, source="cli")
    db.replace_messages(sid, rows)


def _sql(env, statement: str, *params) -> None:
    env[2]._execute_write(lambda conn: conn.execute(statement, params))


def _age(env, seconds: float) -> None:
    _sql(env, "UPDATE messages SET timestamp = timestamp - ?", seconds)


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


@pytest.mark.parametrize("restarted, trimmed", [(True, {0, 4}), (False, {0, 4, 5})])
def test_cold_resume_sends_notes_and_keeps_them_for_the_turn(wire_env, restarted, trimmed):  # noqa: F811
    _seed(wire_env, _HOUR if restarted else 1)
    agent = history = None
    if not restarted:
        agent = _agent(wire_env)
        [warm], result = _run(wire_env, "deploy", agent=agent)
        assert _results(warm) == [_whole(r) for r in _RESULTS]
        history = result["messages"]
        _age(wire_env, _HOUR)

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

    _, _, db, sid = wire_env
    for n in (0, 4, 5):
        [(session_id, row_id)] = _NOTE.findall(after[n])
        found = json.loads(session_search(
            db=db, current_session_id=sid, session_id=session_id, around_message_id=int(row_id), window=1))
        assert [m["content"] for m in found["messages"] if m["id"] == int(row_id)] == [_RESULTS[n]]


def test_the_rewrite_changes_only_the_trimmed_rows(wire_env):  # noqa: F811
    def stored():
        with wire_env[2]._read_ctx() as conn:
            rows = conn.execute("SELECT * FROM messages WHERE active = 1 ORDER BY id").fetchall()
        return [{k: r[k] for k in r.keys() if k not in ("id", "display_order")} for r in rows]

    _seed(wire_env, _HOUR)
    before = stored()
    _run(wire_env)
    after = stored()
    assert len(after) == len(before) + 2
    changed = {n: {k for k in old if old[k] != new[k]} for n, (old, new) in enumerate(zip(before, after)) if old != new}
    assert changed == dict.fromkeys((2, 18), {"content", "api_content", "display_kind", "display_identity"})


def test_a_trimmed_file_can_be_read_again(wire_env, tmp_path):  # noqa: F811
    source = tmp_path / "notes.txt"
    source.write_text("\n".join(f"line {n} of the file" for n in range(900)), encoding="utf-8")
    read = _tc_resp("read_file", json.dumps({"path": str(source), "limit": 900}))
    _, _, db, sid = wire_env
    db.create_session(sid, source="cli")
    agent = _agent(wire_env)
    _run(wire_env, "read it", agent=agent, history=[], replies=[read])
    for prompt in ("one", "two", "three"):
        _run(wire_env, prompt, agent=agent)
    _age(wire_env, _HOUR)

    (first, second), _ = _run(wire_env, "read it again", agent=agent, replies=[read])
    assert _NOTE.search(_results(first)[0])
    assert "line 899 of the file" in _results(second)[-1]


def _assert_untouched(env, **kwargs) -> None:
    _, _, db, sid = env
    before = [m["id"] for m in db.get_messages(sid)]
    [request], _ = _run(env, **kwargs)
    assert _results(request) == [_whole(r) for r in _RESULTS]
    assert [m["id"] for m in db.get_messages(sid)][:len(before)] == before


@pytest.mark.parametrize("breakage", ["commit raises", "store cannot archive", "compression in progress"])
def test_a_failed_commit_sends_the_originals(wire_env, monkeypatch, breakage):  # noqa: F811
    _, _, db, sid = wire_env
    _seed(wire_env, _HOUR)

    def fail(*_args, **_kwargs):
        raise RuntimeError("disk full")

    if breakage == "compression in progress":
        assert db.try_acquire_compression_lock(sid, "other-process")
    else:
        monkeypatch.setattr(db, "archive_and_compact", fail if breakage == "commit raises" else None)
    _assert_untouched(wire_env)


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
