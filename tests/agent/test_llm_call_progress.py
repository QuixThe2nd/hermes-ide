"""Per-call LLM progress events (agent side): one llm.calling event per
real model API call — every loop iteration, every retry of a failed call,
and every transport-level reconnect inside an announced call — carrying
the model and the 1-based attempt. Subagents stay silent; auxiliary LLM
calls never pin a base and never row. The response's served model corrects
the line of its own request (llm.served), never another one."""

import contextvars
import json
from pathlib import Path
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


_SERVED_SCENARIOS = json.loads(
    (Path(__file__).resolve().parents[2] / "internal/injectionlabels/testdata/served_model_scenarios.json")
    .read_text("utf-8"))["scenarios"]


def _respond(agent, served, deployment=False):
    """The response names its model: in the proxy's header, or in a stream event."""
    from agent.served_model import capture_served_model_from_event, capture_served_model_from_stream
    if deployment:
        capture_served_model_from_stream(
            agent, SimpleNamespace(response=SimpleNamespace(headers={"x-litellm-model-name": served})))
    else:
        capture_served_model_from_event(agent, {"type": "response.created", "response": {"model": served}})


@pytest.mark.parametrize("scenario", _SERVED_SCENARIOS, ids=lambda s: s["name"])
def test_shared_served_model_scenario(scenario):
    """Each request runs in its own context, as its worker thread does, so a
    response can arrive after newer requests went out."""
    from agent.context_injection_cards import emit_llm_call
    from gateway.context_injection_labels import llm_call_heading

    events, contexts, ids = [], [contextvars.Context()], [None]
    agent = _codex_stand_in(tool_progress_callback=lambda *a: events.append(a))
    for step in scenario["steps"]:
        events.clear()
        if "send" in step:
            agent.model, agent.base_url, agent.provider, attempt = step["send"]
            contexts.append(contextvars.copy_context())
            contexts[-1].run(emit_llm_call, agent, attempt - 1)
            kind, call = "llm.calling", events[0][3]["call"]
            assert call and call not in ids
            ids.append(call)
        else:
            contexts[step["call"]].run(_respond, agent, step["served"], step["deployment"])
            kind, call = "llm.served", ids[step["call"]]
        shown = [(e[0], e[3]["call"], llm_call_heading(e[3]["model"], e[3]["attempt"])) for e in events]
        assert shown == ([(kind, call, step["line"])] if step["line"] else []), step


def test_the_line_names_the_wire_model_and_ends_with_the_call():
    """Request middleware may rewrite the model; a response read after the
    call returned (a turn-end summary request) has no line to correct."""
    agent = _new_test_agent()
    agent.model = "vendor/test-model"
    rewrite = lambda kwargs, **_: SimpleNamespace(
        payload={**kwargs, "model": "vendor/rewritten"}, original_payload=kwargs, trace=[])
    with patch("hermes_cli.middleware.apply_llm_request_middleware", side_effect=rewrite):
        _, calls = _run(agent, [_mock_response(content="done")])
    assert [c[3]["model"] for c in calls] == ["vendor/rewritten"]
    assert agent.client.chat.completions.create.call_args.kwargs["model"] == "vendor/rewritten"

    late = []
    agent.tool_progress_callback = lambda *a, **k: late.append(a)
    _respond(agent, "other-model")
    assert late == [] and agent.last_served_model == "other-model"


def test_a_deployment_id_is_not_shown_as_a_model_name():
    from agent.context_injection_cards import emit_llm_call
    from agent.served_model import capture_served_model_from_stream

    events = []
    agent = _codex_stand_in(tool_progress_callback=lambda *a: events.append(a))
    headers = {"x-litellm-model-id": "team-deployment-a"}
    emit_llm_call(agent, 0)
    capture_served_model_from_stream(agent, SimpleNamespace(response=SimpleNamespace(headers=headers)))
    assert [e[0] for e in events] == ["llm.calling"]
    assert agent.last_served_model == "team-deployment-a"  # the footer keeps its fallback


def test_child_agent_and_broken_display_are_harmless():
    """A child agent runs in a copy of its parent's context; its responses
    must not rename the parent's line. A raising display loses nothing else."""
    from agent.context_injection_cards import emit_llm_call

    events = []
    parent, child = (_codex_stand_in(platform=platform, tool_progress_callback=lambda *a: events.append(a))
                     for platform in ("discord", "subagent"))
    emit_llm_call(parent, 0)
    contextvars.copy_context().run(_respond, child, "child-model")
    assert [e[0] for e in events] == ["llm.calling"]

    parent.tool_progress_callback = lambda *a: 1 / 0
    _respond(parent, "served-model", deployment=True)
    assert (parent.last_served_model, child.last_served_model) == ("served-model", "child-model")
