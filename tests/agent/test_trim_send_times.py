"""Every request that sends a chat's cached prompt again counts as a send of that chat for the cold-cache trim.

A send that goes unrecorded lets the next turn shorten old results although the provider still caches them.
"""

from __future__ import annotations

import time
from contextlib import contextmanager, nullcontext
from types import SimpleNamespace

import httpx
import pytest

from agent.background_review import build_cache_parity_fork, spawn_background_review_thread
from agent.chat_completion_helpers import _StreamingCall
from agent.side_question import answer_side_question
from agent.turn_usage_metrics import record_model_send
from tests.agent.test_cold_cache_trim import (  # noqa: F401
    _HOUR, _MARKED, _UNMARKED, _agent, _around_send_writes, _configure, _held, _noted, _only_turn_requests, _pass_time,
    _refuse_send_times, _rows, _run, _seed, wire_env,
)
from tests.agent.test_api_content_sidecar import _chat_requests, _text_resp


def _side_question(agent, history) -> None:
    assert answer_side_question("what did the build print?", history, parent_agent=agent) == "DONE"


def _review(agent, history) -> None:
    run, _prompt = spawn_background_review_thread(agent, history, review_skills=True, task_cfg={})
    run()


_FORKS = pytest.mark.parametrize("ask", [_side_question, _review])


def _finished_turn(env, route=_MARKED):
    """An agent that has just answered in a chat with old results, whose cache then expires."""
    _seed(env, 10)
    agent = _agent(env, route=route)
    _run(env, agent=agent)
    return agent


def _fork_requests(env, agent, ask) -> list:
    _, handler, db, sid = env
    handler.captured_requests.clear()
    handler.response_queue.clear()
    ask(agent, db.get_messages_as_conversation(sid))
    return _chat_requests(handler)


def _session(env) -> dict:
    ignored = {"last_model_send_at"}
    return {key: value for key, value in env[2].get_session(env[3]).items() if key not in ignored}


@_FORKS
@pytest.mark.parametrize("route", [_MARKED, _UNMARKED], ids=["marked", "unmarked"])
def test_a_fork_on_the_same_model_keeps_the_chat_warm(wire_env, monkeypatch, ask, route):  # noqa: F811
    _, _, db, sid = wire_env
    agent = _finished_turn(wire_env, route)
    _pass_time(monkeypatch, 2 * _HOUR)
    rows, session, sessions = _rows(wire_env), _session(wire_env), db.session_count()

    before = time.time()
    assert len(_fork_requests(wire_env, agent, ask)) == 1
    assert before <= db.last_model_send_at(sid) <= time.time()
    assert agent._last_model_send == (sid, db.last_model_send_at(sid))
    # Nothing else of the fork reaches the chat.
    assert _rows(wire_env) == rows and _session(wire_env) == session and db.session_count() == sessions
    assert agent.session_id == sid and agent._session_db is db

    [live], _ = _run(wire_env, "and now?", agent=agent)
    assert _noted(live) == []
    monkeypatch.setattr(agent, "_last_model_send", (None, None))
    [restarted], _ = _run(wire_env, "still there?", agent=_agent(wire_env, route=route))
    assert _noted(restarted) == []


@_FORKS
def test_a_fork_time_that_cannot_be_stored_still_keeps_the_running_chat_warm(wire_env, monkeypatch, ask):  # noqa: F811
    agent = _finished_turn(wire_env)
    _pass_time(monkeypatch, 2 * _HOUR)
    _refuse_send_times(wire_env)
    assert len(_fork_requests(wire_env, agent, ask)) == 1
    [live], _ = _run(wire_env, "and now?", agent=agent)
    assert _noted(live) == []


def test_a_busy_store_delays_a_fork_only_briefly(wire_env, monkeypatch):  # noqa: F811
    agent = _finished_turn(wire_env)
    took = _around_send_writes(monkeypatch, wire_env[2], lambda: _held(wire_env[2], "another connection"))
    assert len(_fork_requests(wire_env, agent, _side_question)) == 1
    assert len(took) == 1 and took[0] < 2


def test_a_fork_stores_nothing_while_trimming_is_off(wire_env):  # noqa: F811
    _configure("compression: {trim_after_cache_expiry: false}")
    agent = _finished_turn(wire_env)
    assert len(_fork_requests(wire_env, agent, _side_question)) == 1
    assert wire_env[2].last_model_send_at(wire_env[3]) is None


def _fork(agent):
    fork, _runtime, routed = build_cache_parity_fork(agent, {}, max_iterations=1)
    assert not routed
    return fork


def _route_elsewhere(agent):
    fork, _runtime, routed = build_cache_parity_fork(
        agent, {"provider": "custom", "model": "other-model", "base_url": agent.base_url, "api_key": "k"},
        max_iterations=1)
    assert routed
    return fork


def _fall_back(agent):
    fork = _fork(agent)
    fork.model = "fallback-model"
    return fork


def _compact(agent):
    fork = _fork(agent)
    fork.context_compressor.compression_count = 1
    return fork


@pytest.mark.parametrize("other", [_route_elsewhere, _fall_back, _compact])
def test_a_fork_that_sends_another_prefix_is_not_recorded(wire_env, monkeypatch, other):  # noqa: F811
    _, _, db, sid = wire_env
    agent = _finished_turn(wire_env)
    fork = other(agent)
    stored, known = db.last_model_send_at(sid), agent._last_model_send
    _pass_time(monkeypatch, 60)
    record_model_send(fork)
    assert (db.last_model_send_at(sid), agent._last_model_send) == (stored, known)


def test_a_fork_belongs_to_the_session_it_was_made_from(wire_env, monkeypatch):  # noqa: F811
    _, _, db, sid = wire_env
    agent = _finished_turn(wire_env)
    fork = _fork(agent)
    db.create_session("next", "cli", parent_session_id=sid)
    agent.session_id, agent._last_model_send = "next", ("next", 1.0)
    _pass_time(monkeypatch, 60)
    before = time.time()
    record_model_send(fork)
    assert db.last_model_send_at(sid) >= before
    assert db.last_model_send_at("next") is None and agent._last_model_send == ("next", 1.0)


def _summary_agent(env, monkeypatch, mode, replies):
    """An agent whose provider answers with ``replies``. The mock server does not speak Anthropic Messages."""
    texts = list(replies)

    def create(**_kwargs):
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=texts.pop(0))], stop_reason="end_turn",
                               model="m", usage=SimpleNamespace(input_tokens=1, output_tokens=1))

    client = SimpleNamespace(messages=SimpleNamespace(create=create), close=lambda: None)
    monkeypatch.setattr("agent.anthropic_adapter.build_anthropic_client", lambda *_args, **_kwargs: client)
    agent = _agent(env, route={**_MARKED, "api_mode": mode})
    env[1].response_queue[:] = map(_text_resp, replies)
    return agent


@pytest.mark.parametrize("mode", ["chat_completions", "codex_responses", "anthropic_messages"])
@pytest.mark.parametrize("replies", [["summary"], [" ", "summary"]], ids=["first try", "retried"])
def test_every_attempt_at_the_iteration_limit_summary_is_recorded(wire_env, monkeypatch, mode, replies):  # noqa: F811
    _, _, db, sid = wire_env
    _seed(wire_env, 10)
    agent = _summary_agent(wire_env, monkeypatch, mode, replies)
    writes = _around_send_writes(monkeypatch, db, nullcontext)
    before = time.time()
    assert agent._handle_max_iterations(db.get_messages_as_conversation(sid), 5) == "summary"
    assert len(writes) == len(replies)
    assert before <= db.last_model_send_at(sid) <= time.time()


def _anthropic_stream_call(agent, stream, client_built=lambda: None) -> _StreamingCall:
    """A streaming request on the Anthropic wire, whose client opens its streams with ``stream``."""
    def client(**_kwargs):
        client_built()
        return SimpleNamespace(messages=SimpleNamespace(stream=stream), close=lambda: None)

    agent.api_mode, agent._create_request_anthropic_client = "anthropic_messages", client
    return _StreamingCall(agent, {"model": "m", "messages": [{"role": "user", "content": "hi"}]}, None)


def test_every_anthropic_stream_attempt_is_recorded_before_it_can_connect(wire_env, monkeypatch):  # noqa: F811
    """Neither attempt gets a reply, yet the provider may have cached the prompt of both."""
    _, _, db, sid = wire_env
    _seed(wire_env, 10)
    monkeypatch.setenv("HERMES_STREAM_RETRIES", "1")
    writes = _around_send_writes(monkeypatch, db, nullcontext)
    stored_when_opened = []

    class NoReply:
        def __enter__(self):
            raise httpx.ConnectError("no reply")

        def __exit__(self, *_exc):
            return False

    def stream(**_kwargs):
        stored_when_opened.append(len(writes))
        return NoReply()

    before = time.time()
    with pytest.raises(httpx.ConnectError):
        _anthropic_stream_call(_agent(wire_env), stream).run()
    assert stored_when_opened == [1, 2]
    assert before <= db.last_model_send_at(sid) <= time.time()


@pytest.mark.parametrize("retired_by", ["stop", "session move"])
@pytest.mark.parametrize("during", ["client creation", "send time write"])
def test_an_anthropic_request_retired_before_dispatch_opens_no_stream(  # noqa: F811
        wire_env, monkeypatch, retired_by, during):
    """A stream opened for it would be unknown to the interrupt code, which then could not stop it (#98974)."""
    _seed(wire_env, 10)
    agent, opened = _agent(wire_env), []

    def retire():
        if retired_by == "session move":
            agent.session_id = "next"
            return
        agent._interrupt_requested = True
        deadline = time.monotonic() + 10
        while not call._request_cancelled["value"] and time.monotonic() < deadline:
            time.sleep(0.01)

    @contextmanager
    def retire_after_write():
        yield
        retire()

    if during == "send time write":
        _around_send_writes(monkeypatch, wire_env[2], retire_after_write)
    call = _anthropic_stream_call(
        agent, lambda **_kwargs: opened.append(True), retire if during == "client creation" else lambda: None)
    with pytest.raises(InterruptedError):
        call.run()
    assert call._call_done.wait(10)
    assert opened == []


@pytest.mark.parametrize("streaming", [False, True])
def test_a_moa_turn_is_recorded_when_its_aggregator_is_asked(wire_env, monkeypatch, streaming):  # noqa: F811
    """The advisors read their own view of the chat, so their requests do not keep its prompt cached."""
    _, _, db, sid = wire_env
    _configure("""
moa:
  default_preset: review
  presets:
    review:
      reference_models: [{provider: openai-codex, model: gpt-5.5}]
      aggregator: {provider: openrouter, model: anthropic/claude-opus-4.8}
""")
    order = []

    def call_llm(**kwargs):
        kwargs.get("on_request_start", lambda: None)()  # call_llm reports each request it sends
        order.append(kwargs["task"])
        message = SimpleNamespace(content="done", tool_calls=[])
        return SimpleNamespace(
            choices=[SimpleNamespace(message=message, finish_reason="stop")], usage=None, model="m")

    monkeypatch.setattr("agent.moa_loop.call_llm", call_llm)
    agent = _agent(wire_env, route={"provider": "moa", "model": "review", "api_key": "x", "base_url": "http://127.0.0.1/v1"})
    monkeypatch.setattr(db, "record_model_send", lambda *_args: order.append("recorded"))
    _seed(wire_env, 10)
    agent.run_conversation(
        "continue", conversation_history=db.get_messages_as_conversation(sid), task_id="t",
        **({"stream_callback": lambda _text: None} if streaming else {}))
    assert order == ["moa_reference", "recorded", "moa_aggregator"]


@pytest.mark.parametrize("marker, inherits", [("_branched_from", True), ("_delegate_from", False), (None, False)])
def test_a_branch_starts_as_warm_as_its_parent(wire_env, marker, inherits):  # noqa: F811
    """A branch copies its parent's prompt, which the provider may have cached a moment ago."""
    _, _, db, sid = wire_env
    _seed(wire_env, 10)
    db.record_model_send(sid, 1234.5)
    db.create_session("child", "cli", parent_session_id=sid, model_config={marker: sid} if marker else None)
    assert db.last_model_send_at("child") == (1234.5 if inherits else None)
    db.record_model_send(sid, 2000.0)
    db.create_session("child", "cli", parent_session_id=sid)
    assert db.last_model_send_at("child") == (1234.5 if inherits else None)
