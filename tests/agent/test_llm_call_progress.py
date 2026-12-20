"""Per-call LLM progress events (agent side): one llm.calling event per
real model API call — every loop iteration, every retry of a failed call,
and every transport-level reconnect inside an announced call — carrying
the model and the 1-based attempt. Subagents stay silent; auxiliary LLM
calls never pin a base and never row."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from tests.agent.test_413_compression import _mock_response, _new_test_agent


@pytest.fixture(autouse=True)
def _no_retry_sleep(monkeypatch):
    """Retries assert behavior, not timing."""
    import time as _time
    monkeypatch.setattr(_time, "sleep", lambda *_a, **_k: None)
    from agent import retry_utils
    monkeypatch.setattr(retry_utils, "jittered_backoff", lambda *a, **k: 0.0)


def _run(agent, responses):
    events = []
    agent.tool_progress_callback = lambda *a, **k: events.append(a)
    agent.client.chat.completions.create.side_effect = responses
    with (
        patch("model_tools.handle_function_call", return_value="ok"),
        patch.object(agent, "_persist_session"),
        patch.object(agent, "_save_trajectory"),
        patch.object(agent, "_cleanup_task_resources"),
    ):
        result = agent.run_conversation("hello")
    return result, [e for e in events if e[0] == "llm.calling"]


def test_one_event_per_model_call_across_iterations():
    agent = _new_test_agent()
    agent.model = "vendor/test-model"
    tc = SimpleNamespace(
        id="tc1", type="function",
        function=SimpleNamespace(name="web_search", arguments='{"query":"x"}'),
    )
    tool_turn = _mock_response(content=None, finish_reason="stop", tool_calls=[tc])
    result, calls = _run(agent, [tool_turn, _mock_response(content="done")])
    assert result["completed"] is True
    assert agent.client.chat.completions.create.call_count == 2
    assert [(c[3]["model"], c[3]["attempt"]) for c in calls] == [("vendor/test-model", 1)] * 2


def test_retry_of_a_failed_call_numbers_the_attempt():
    agent = _new_test_agent()
    agent.model = "vendor/test-model"
    err = Exception("upstream broke")
    err.status_code = 500
    result, calls = _run(agent, [err, _mock_response(content="recovered")])
    assert result["completed"] is True
    assert [c[3]["attempt"] for c in calls] == [1, 2]


def test_subagent_turns_stay_silent():
    agent = _new_test_agent()
    agent.platform = "subagent"
    result, calls = _run(agent, [_mock_response(content="hi")])
    assert result["completed"] is True
    assert calls == []


def _codex_stand_in(**overrides):
    """Stand-in agent for run_codex_stream (see test_codex_first_event_timing)."""
    attrs = dict(
        session_id="", provider="openai-codex", model="vendor/test-model",
        platform=None, _interrupt_requested=False, _last_api_first_chunk_at=None,
        _touch_activity=lambda *_: None, _fire_stream_delta=lambda *_: None,
        _fire_reasoning_delta=lambda *_: None, _client_log_context=lambda: "")
    return SimpleNamespace(**{**attrs, **overrides})


def _reconnecting_client():
    """First physical request dies on connect; the inner retry succeeds."""
    import httpx
    state = {"attempts": 0}

    def create(**_):
        state["attempts"] += 1
        if state["attempts"] == 1:
            raise httpx.ConnectError("transient connect failure")
        return iter([
            {"type": "response.created", "response": {"id": "f", "status": "in_progress"}},
            {"type": "response.output_text.delta", "delta": "Yes."},
            {"type": "response.completed", "response": {"id": "f", "status": "completed"}},
        ])

    return SimpleNamespace(responses=SimpleNamespace(create=create)), state


@pytest.mark.parametrize("pin,boundary,expected", [
    (True, False, [1, 2]),   # the reconnect rows, numbered on from the outer attempt
    (False, False, []),      # auxiliary paths never pin a base: silent
    (True, True, [1]),       # the turn boundary kills the pinned base
])
def test_codex_stream_reconnect_rows(pin, boundary, expected):
    """A transport retry inside one announced call is a second real HTTP
    request: it rows only off a live pinned base, continuing the count."""
    from agent.codex_runtime import run_codex_stream
    from agent.context_injection_cards import emit_llm_call

    events = []
    agent = _codex_stand_in(
        tool_progress_callback=lambda *a: events.append(a),
        _current_api_request_id="t:api:1")
    if pin:
        emit_llm_call(agent, 0)  # the outer loop's row for the announced call
    if boundary:
        agent._current_api_request_id = ""
    client, state = _reconnecting_client()

    result = run_codex_stream(agent, {"model": "vendor/test-model"}, client=client)

    assert result.status == "completed"
    assert state["attempts"] == 2
    assert [e[3]["attempt"] for e in events if e[0] == "llm.calling"] == expected


def test_chat_stream_retry_continues_the_count(monkeypatch):
    """The chat-completions streaming retry loop re-opens the wire inside
    the announced call: the re-send gets a row numbered on from the outer
    attempt."""
    import httpx
    from agent.context_injection_cards import emit_llm_call
    from tests.agent.test_stream_interrupt_retry import _make_agent

    monkeypatch.setenv("HERMES_STREAM_RETRIES", "1")
    agent = _make_agent(model="vendor/test-model")
    agent._current_api_request_id = "t:api:1"
    events = []
    agent.tool_progress_callback = lambda *a, **k: events.append(a)
    attempts = {"n": 0}

    def always_fail(*_a, **_k):
        attempts["n"] += 1
        raise httpx.ConnectError("connection reset")

    mock_client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=always_fail)))
    agent._create_request_openai_client = lambda *a, **k: mock_client
    agent._close_request_openai_client = lambda *a, **k: None

    emit_llm_call(agent, 0)
    with pytest.raises(httpx.ConnectError):
        agent._interruptible_streaming_api_call({"model": "vendor/test-model"})

    assert attempts["n"] == 2
    assert [e[3]["attempt"] for e in events if e[0] == "llm.calling"] == [1, 2]

@pytest.mark.parametrize("base_request_id,current_request_id,base_attempt,extra", [
    ("t:api:1", "t:api:2", 1, 1),   # stale base from an earlier request
    ("", "", 1, 1),                 # nothing pinned
    ("t:api:1", "", 1, 1),          # turn boundary cleared the request id
    ("t:api:1", "t:api:1", 0, 1),   # invalid base
    ("t:api:1", "t:api:1", 1, 0),   # the announced first pass is not a retry
])
def test_llm_call_retry_attempt_rejects_non_continuations(
        base_request_id, current_request_id, base_attempt, extra):
    from agent.context_injection_cards import llm_call_retry_attempt
    assert llm_call_retry_attempt(
        base_request_id, current_request_id, base_attempt, extra) is None


def test_subagent_inner_retry_stays_silent():
    from agent.context_injection_cards import emit_llm_call, emit_llm_call_retry

    events = []
    agent = _codex_stand_in(
        platform="subagent", tool_progress_callback=lambda *a: events.append(a),
        _current_api_request_id="t:api:1",
    )
    assert emit_llm_call(agent, 0) is False
    assert emit_llm_call_retry(agent, 1) is False
    assert events == []
