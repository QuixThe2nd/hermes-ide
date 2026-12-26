"""agent.served_model — per-response served-model capture behind routing proxies (#54864)."""

from __future__ import annotations

from types import SimpleNamespace

import httpx
import openai
import pytest

from agent.served_model import (
    capture_served_model_from_stream,
    capture_served_reasoning_effort_from_event,
    is_displayable_served_model,
    install_served_model_capture,
    result_model_fields,
    reset_served_reasoning_effort,
    served_model_from_headers,
    served_reasoning_effort,
    store_served_model,
    store_served_reasoning_effort,
)


class _Agent:
    model = "hermes-router"
    _fallback_activated = False
    _primary_runtime: dict = {}


def test_httpx_hook_captures_litellm_header_and_preserves_when_absent():
    served = {"value": "gpt-4o-2024-11-20"}

    def handler(request: httpx.Request) -> httpx.Response:
        headers = {"x-litellm-model-id": served["value"]} if served["value"] else {}
        return httpx.Response(200, json={
            "id": "c", "object": "chat.completion", "created": 0, "model": "hermes-router",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
        }, headers=headers)

    client = openai.OpenAI(api_key="x", base_url="http://proxy.test/v1",
                           http_client=httpx.Client(transport=httpx.MockTransport(handler)), max_retries=0)
    agent = _Agent()
    install_served_model_capture(agent, client)
    install_served_model_capture(agent, client)  # idempotent: one hook per client
    assert len(client._client.event_hooks["response"]) == 1

    client.chat.completions.create(model="hermes-router", messages=[{"role": "user", "content": "hi"}])
    assert result_model_fields(agent) == {"requested_model": "hermes-router", "served_model": "gpt-4o-2024-11-20"}

    served["value"] = ""  # no routing header: the previously captured displayable value survives
    client.chat.completions.create(model="hermes-router", messages=[{"role": "user", "content": "hi"}])
    assert result_model_fields(agent) == {
        "requested_model": "hermes-router",
        "served_model": "gpt-4o-2024-11-20",
    }

    served["value"] = "HERMES-ROUTER"  # an alias echo must not replace the real deployment
    client.chat.completions.create(model="hermes-router", messages=[{"role": "user", "content": "hi"}])
    assert agent.last_served_model == "gpt-4o-2024-11-20"

    # Hermes' own fallback route surfaces when no proxy value has been captured.
    agent.last_served_model = None
    agent._fallback_activated = True
    agent._primary_runtime = {"model": "gpt-5.6-sol"}
    agent.model = "qwen/qwen3.8-max"
    assert result_model_fields(agent) == {"requested_model": "gpt-5.6-sol", "served_model": "qwen/qwen3.8-max"}


def test_served_model_from_headers_model_name_wins_over_model_id():
    assert served_model_from_headers({
        "x-litellm-model-name": "xai/grok-4.6",
        "x-litellm-model-id": "gpt-4o-2024-11-20",
    }) == "xai/grok-4.6"


def test_served_model_from_headers_skips_undisplayable_name_for_displayable_id():
    assert served_model_from_headers({
        "x-litellm-model-name": "3132475889042",
        "x-litellm-model-id": "gpt-4o-2024-11-20",
    }) == "gpt-4o-2024-11-20"


def test_is_displayable_served_model():
    assert is_displayable_served_model("3132475889042") is False
    assert is_displayable_served_model("http://192.168.30.20:8792/p/xai") is False
    assert is_displayable_served_model("https://example.com/model") is False
    assert is_displayable_served_model("xai/grok-4.6") is True
    assert is_displayable_served_model("gpt-4o-2024-11-20") is True
    assert is_displayable_served_model("31324f758efb073636feda516865fd641caf2eb384a3e86bd0fe7e5d80aca6c4") is False


@pytest.mark.parametrize(("requested", "candidate"), [
    ("hermes", "hermes"),
    ("router/Hermes", "HERMES"),
    ("hermes", "router/hermes"),
])
def test_store_served_model_skips_requested_alias(requested, candidate):
    agent = _Agent()
    agent.model = requested
    agent.last_served_model = "glm-5.3-flash"

    store_served_model(agent, candidate)

    assert agent.last_served_model == "glm-5.3-flash"


def test_store_served_model_leaves_alias_only_capture_unset():
    agent = _Agent()
    agent.model = "router/Hermes"

    store_served_model(agent, "HERMES")

    assert not hasattr(agent, "last_served_model")
    assert result_model_fields(agent) == {"requested_model": "router/Hermes", "served_model": None}

    store_served_model(agent, " zai/glm-5.3-flash ")
    assert agent.last_served_model == "zai/glm-5.3-flash"

    store_served_model(agent, "hermes")
    assert agent.last_served_model == "zai/glm-5.3-flash"


@pytest.mark.parametrize("value", [
    None,
    "",
    "3132475889042",
    "https://example.com/model",
])
def test_store_served_model_skips_undisplayable_values(value):
    agent = _Agent()
    agent.last_served_model = "glm-5.3-flash"

    store_served_model(agent, value)

    assert agent.last_served_model == "glm-5.3-flash"


def test_stream_capture_does_not_replace_real_model_with_requested_alias():
    agent = _Agent()
    agent.model = "hermes"
    agent.last_served_model = "glm-5.3-flash"
    stream = SimpleNamespace(response=SimpleNamespace(headers={"x-litellm-model-name": "hermes"}))

    capture_served_model_from_stream(agent, stream)

    assert agent.last_served_model == "glm-5.3-flash"


@pytest.mark.parametrize("headers", [
    {"x-litellm-model-id": "31324f758efb073636feda516865fd641caf2eb384a3e86bd0fe7e5d80aca6c4"},
    {"x-litellm-model-api-base": "http://192.168.30.20:8792/p/xai"},
    {"x-litellm-model-id": "3132475889042"},
], ids=["hex-id", "api-base-url", "numeric-id"])
def test_undisplayable_only_headers_do_not_capture_or_overwrite(headers):
    assert served_model_from_headers(headers) is None

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={
            "id": "c", "object": "chat.completion", "created": 0, "model": "hermes-router",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
        }, headers=headers)

    client = openai.OpenAI(api_key="x", base_url="http://proxy.test/v1",
                           http_client=httpx.Client(transport=httpx.MockTransport(handler)), max_retries=0)
    agent = _Agent()
    agent.last_served_model = "xai/grok-4.6"
    install_served_model_capture(agent, client)

    client.chat.completions.create(model="hermes-router", messages=[{"role": "user", "content": "hi"}])
    assert agent.last_served_model == "xai/grok-4.6"


# ---------------------------------------------------------------------------
# Router-reported reasoning effort (router_reasoning routes)
# ---------------------------------------------------------------------------

def test_store_served_reasoning_effort_validates_and_preserves():
    agent = _Agent()

    store_served_reasoning_effort(agent, " HIGH ")
    assert agent.last_served_reasoning_effort == "high"
    assert served_reasoning_effort(agent) == "high"

    # Junk never clobbers a previously captured effort.
    for junk in (None, "", "   ", "not an effort", 7, {"effort": "low"}):
        store_served_reasoning_effort(agent, junk)
        assert agent.last_served_reasoning_effort == "high"


def test_served_reasoning_effort_absent_by_default():
    assert served_reasoning_effort(_Agent()) is None


@pytest.mark.parametrize("event", [
    {"type": "response.completed",
     "response": {"model": "zai/glm-5.3-flash", "reasoning": {"effort": "high"}}},
    SimpleNamespace(type="response.completed",
                    response=SimpleNamespace(model="zai/glm-5.3-flash",
                                             reasoning=SimpleNamespace(effort="high"))),
], ids=["dict-event", "namespace-event"])
def test_capture_served_reasoning_effort_from_event(event):
    agent = _Agent()
    capture_served_reasoning_effort_from_event(agent, event)
    assert agent.last_served_reasoning_effort == "high"


@pytest.mark.parametrize("event", [
    {"type": "response.completed", "response": {"model": "zai/glm-5.3-flash"}},
    {"type": "response.completed", "response": {"reasoning": {}}},
    {"type": "response.output_item.done", "response": {"reasoning": {"effort": "high"}}},
    SimpleNamespace(type="response.completed", response=None),
], ids=["no-reasoning", "empty-reasoning", "non-terminal-event", "no-response"])
def test_capture_served_reasoning_effort_ignores_missing_or_wrong_event(event):
    agent = _Agent()
    agent.last_served_reasoning_effort = "medium"
    capture_served_reasoning_effort_from_event(agent, event)
    assert agent.last_served_reasoning_effort == "medium"


# ---------------------------------------------------------------------------
# Per-response reset — a following response missing effort must not inherit
# the previous response's value (stale-footer regression).
# ---------------------------------------------------------------------------

def test_reset_served_reasoning_effort_clears_prior_value():
    agent = _Agent()
    agent.last_served_reasoning_effort = "high"
    reset_served_reasoning_effort(agent)
    assert served_reasoning_effort(agent) is None


def _stream_agent():
    """Minimal stand-in for ``run_codex_stream`` (same shape as
    tests/agent/test_codex_first_event_timing.py)."""
    return SimpleNamespace(
        session_id="",
        provider="custom:litellm",
        model="hermes",
        last_served_reasoning_effort="high",
        _interrupt_requested=False,
        _last_api_first_chunk_at=None,
        _touch_activity=lambda *_: None,
        _fire_stream_delta=lambda *_: None,
        _fire_reasoning_delta=lambda *_: None,
        _client_log_context=lambda: "",
    )


def test_codex_stream_drops_prior_effort_when_response_reports_none():
    """Turn 1's ``high`` must not leak into turn 2's footer when turn 2's
    terminal frame carries no ``reasoning.effort``."""
    from agent.codex_runtime import run_codex_stream

    def events_without_effort():
        yield {"type": "response.created",
               "response": {"id": "fixture", "status": "in_progress"}}
        yield {"type": "response.output_text.delta", "delta": "Yes."}
        yield {"type": "response.completed",
               "response": {"id": "fixture", "status": "completed"}}

    agent = _stream_agent()
    client = SimpleNamespace(
        responses=SimpleNamespace(create=lambda **_: events_without_effort()))

    result = run_codex_stream(agent, {"model": "hermes", "input": "Say Yes."}, client=client)

    assert result.output_text == "Yes."
    assert served_reasoning_effort(agent) is None


def test_codex_stream_captures_fresh_effort_over_prior_value():
    from agent.codex_runtime import run_codex_stream

    def events_with_effort():
        yield {"type": "response.completed",
               "response": {"id": "fixture", "status": "completed",
                            "reasoning": {"effort": "low"}}}

    agent = _stream_agent()
    client = SimpleNamespace(
        responses=SimpleNamespace(create=lambda **_: events_with_effort()))

    run_codex_stream(agent, {"model": "hermes", "input": "Say Yes."}, client=client)

    assert served_reasoning_effort(agent) == "low"


def test_anthropic_request_client_captures_the_served_model(monkeypatch):
    """The Messages route sends through its own SDK client; it reads the header like the OpenAI one."""
    from run_agent import AIAgent

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda _self, request: httpx.Response(
        200, request=request, headers={"x-litellm-model-name": "anthropic/claude-opus-5-6"}, json={
            "id": "m", "type": "message", "role": "assistant", "model": "hermes", "stop_reason": "end_turn",
            "content": [], "usage": {"input_tokens": 1, "output_tokens": 1}}))
    agent = AIAgent.__new__(AIAgent)
    agent.provider, agent.model, agent.api_mode = "custom", "hermes", "anthropic_messages"
    agent._anthropic_api_key, agent._anthropic_base_url = "test-key", "http://proxy.test"
    agent._oauth_1m_beta_disabled = False

    client = agent._create_request_anthropic_client(reason="test")
    client.messages.create(model="hermes", max_tokens=1, messages=[{"role": "user", "content": "hi"}])

    assert agent.last_served_model == "anthropic/claude-opus-5-6"
