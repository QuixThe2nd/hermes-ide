"""Router-owned reasoning routes (``providers:`` ``router_reasoning: true``).

A LiteLLM-style model group (e.g. the ``hermes`` alias) owns both routing and
reasoning effort. On an opted-in route the client must send only the routing
alias: no ``reasoning`` directive at all — not the configured
``agent.reasoning_effort``, not the transport's "medium" default, not a
session ``/reasoning`` override, and not a disable. The only effort the UI may
show is the one the router reports back on the response.
"""

from types import SimpleNamespace

import pytest

from agent.chat_completion_helpers import build_api_kwargs
from agent.router_reasoning import apply_router_reasoning_flag, resolve_router_reasoning
from hermes_cli.config_providers import providers_dict_to_custom_providers

_LITELLM_URL = "http://litellm-proxy.example/v1"
_MESSAGES = [
    {"role": "system", "content": "You are Hermes Agent."},
    {"role": "user", "content": "Ping"},
]


def _providers(entry):
    return providers_dict_to_custom_providers({"litellm": entry})


def _resolve(model="hermes", provider="custom:litellm", api_mode="codex_responses", entry=None):
    return resolve_router_reasoning(
        provider=provider,
        model=model,
        base_url=_LITELLM_URL,
        api_mode=api_mode,
        custom_providers=_providers(entry if entry is not None else {
            "api": _LITELLM_URL,
            "transport": "codex_responses",
            "key_env": "LITELLM_API_KEY",
            "models": {"hermes": {"router_reasoning": True}},
        }),
    )


# ---------------------------------------------------------------------------
# resolve_router_reasoning — config resolution
# ---------------------------------------------------------------------------

def test_per_model_flag_opts_in_only_that_model():
    assert _resolve(model="hermes") is True
    assert _resolve(model="claude-opus-5-5") is False


def test_entry_level_flag_covers_every_model_on_the_entry():
    entry = {
        "api": _LITELLM_URL,
        "transport": "codex_responses",
        "router_reasoning": True,
        "models": {"hermes": {}},
    }
    assert _resolve(model="hermes", entry=entry) is True
    assert _resolve(model="claude-opus-5-5", entry=entry) is True


def test_flag_must_survive_config_normalization():
    """The whitelist normalizer must not drop the key before resolution."""
    normalized = _providers({
        "api": _LITELLM_URL,
        "transport": "codex_responses",
        "router_reasoning": True,
        "models": {"hermes": {"router_reasoning": True}},
    })[0]
    assert normalized.get("router_reasoning") is True
    assert normalized["models"]["hermes"].get("router_reasoning") is True


def test_list_of_named_models_structure_resolves():
    """Real deployed profile shape: ``providers.litellm.models`` is a list of
    ``{name: ...}`` rows (default provider ``custom:litellm``). The flag on the
    ``hermes`` row must survive normalization and resolve only for that model."""
    entry = {
        "api": _LITELLM_URL,
        "transport": "codex_responses",
        "key_env": "LITELLM_API_KEY",
        "models": [
            {"name": "hermes", "router_reasoning": True},
            {"name": "glm-5.3-flash"},
            {"name": "claude-opus-5-5"},
        ],
    }
    assert _resolve(model="hermes", entry=entry) is True
    assert _resolve(model="glm-5.3-flash", entry=entry) is False
    assert _resolve(model="claude-opus-5-5", entry=entry) is False


def test_other_routes_stay_untouched():
    # A different endpoint (base_url) never matches the litellm entry.
    assert resolve_router_reasoning(
        provider="custom", model="hermes", base_url="http://other.example/v1",
        api_mode="codex_responses", custom_providers=_providers({
            "api": _LITELLM_URL, "router_reasoning": True, "models": {},
        }),
    ) is False
    # Non-Responses api_mode is out of scope: chat-completions keeps its own contract.
    assert _resolve(api_mode="chat_completions") is False
    # No configured entries at all.
    assert resolve_router_reasoning(
        provider="custom", model="hermes", base_url=_LITELLM_URL,
        api_mode="codex_responses", custom_providers=[],
    ) is False


def test_apply_flag_sets_agent_attribute():
    agent = SimpleNamespace(
        provider="custom:litellm", model="hermes", base_url=_LITELLM_URL,
        api_mode="codex_responses", _custom_providers=None,
    )
    apply_router_reasoning_flag(agent, _providers({
        "api": _LITELLM_URL, "transport": "codex_responses",
        "models": {"hermes": {"router_reasoning": True}},
    }))
    assert agent._router_reasoning is True

    apply_router_reasoning_flag(agent, [])
    assert agent._router_reasoning is False


# ---------------------------------------------------------------------------
# wire shape — the Responses request carries no client reasoning directive
# ---------------------------------------------------------------------------

def _codex_agent(*, router_reasoning: bool, reasoning_config):
    agent = SimpleNamespace(
        api_mode="codex_responses",
        model="hermes",
        provider="custom:litellm",
        base_url=_LITELLM_URL,
        tools=[{"type": "function", "function": {"name": "terminal", "parameters": {"type": "object"}}}],
        max_tokens=4096,
        reasoning_config=reasoning_config,
        request_overrides={},
        session_id="sess-test",
        text_verbosity=None,
        _codex_reasoning_replay_enabled=True,
        _claude_code_plan_identity=False,
        _router_reasoning=router_reasoning,
        _resolved_api_call_timeout=lambda: 60.0,
        _prepare_messages_for_non_vision_model=lambda msgs: msgs,
        _github_models_reasoning_extra_body=lambda: None,
    )

    class _Transport:
        def build_kwargs(self, **params):
            from agent.transports.codex import ResponsesApiTransport

            return ResponsesApiTransport().build_kwargs(**params)

    agent._get_transport = lambda: _Transport()
    return agent


@pytest.mark.parametrize("reasoning_config", [
    {"enabled": True, "effort": "max"},   # agent.reasoning_effort: max
    {"enabled": True, "effort": "low"},   # a session /reasoning override
    {"enabled": False},                   # reasoning_effort: none
    None,                                 # unset — must not send the "medium" default
])
def test_router_route_omits_reasoning_directive(reasoning_config):
    agent = _codex_agent(router_reasoning=True, reasoning_config=reasoning_config)
    kwargs = build_api_kwargs(agent, list(_MESSAGES), tools_for_api=agent.tools)
    assert kwargs["model"] == "hermes"
    assert "reasoning" not in kwargs
    # Encrypted-content include stays: replay plumbing, not an effort ask.
    assert kwargs.get("include") == ["reasoning.encrypted_content"]


def test_unflagged_route_keeps_client_effort():
    """Other routes' behavior is unchanged: configured effort goes on the wire."""
    agent = _codex_agent(router_reasoning=False,
                         reasoning_config={"enabled": True, "effort": "max"})
    kwargs = build_api_kwargs(agent, list(_MESSAGES), tools_for_api=agent.tools)
    assert kwargs["reasoning"]["effort"] == "max"


def test_router_route_explicit_request_override_still_wins():
    """providers.<id>.extra_body / request_overrides is the deliberate escape hatch."""
    agent = _codex_agent(router_reasoning=True,
                         reasoning_config={"enabled": True, "effort": "max"})
    agent.request_overrides = {"reasoning": {"effort": "low"}}
    kwargs = build_api_kwargs(agent, list(_MESSAGES), tools_for_api=agent.tools)
    assert kwargs["reasoning"] == {"effort": "low"}


# ---------------------------------------------------------------------------
# turn result — the returned effort travels to the gateway footer
# ---------------------------------------------------------------------------

def test_finalize_turn_reports_served_reasoning_effort():
    from agent.turn_finalizer import finalize_turn
    from tests.agent.test_turn_finalizer_cleanup_guard import _StubAgent

    agent = _StubAgent(raise_in=())
    agent.last_served_reasoning_effort = "high"
    result = finalize_turn(
        agent,
        final_response="done",
        api_call_count=1,
        interrupted=False,
        failed=False,
        messages=[{"role": "user", "content": "q"},
                  {"role": "assistant", "content": "done"}],
        conversation_history=None,
        effective_task_id="task-1",
        turn_id="turn-1",
        user_message="q",
        original_user_message="q",
        _should_review_memory=False,
        _turn_exit_reason="text_response(stop)",
    )
    assert result["served_reasoning_effort"] == "high"


def test_finalize_turn_carries_router_reasoning_flag():
    """The route flag rides the turn result so the gateway footer does not need
    the resident agent to decide what effort is honest to show."""
    from agent.turn_finalizer import finalize_turn
    from tests.agent.test_turn_finalizer_cleanup_guard import _StubAgent

    agent = _StubAgent(raise_in=())
    agent._router_reasoning = True
    result = finalize_turn(
        agent,
        final_response="done",
        api_call_count=1,
        interrupted=False,
        failed=False,
        messages=[{"role": "user", "content": "q"},
                  {"role": "assistant", "content": "done"}],
        conversation_history=None,
        effective_task_id="task-1",
        turn_id="turn-1",
        user_message="q",
        original_user_message="q",
        _should_review_memory=False,
        _turn_exit_reason="text_response(stop)",
    )
    assert result["router_reasoning"] is True


def test_finalize_turn_served_effort_defaults_to_none():
    from agent.turn_finalizer import finalize_turn

    from tests.agent.test_turn_finalizer_cleanup_guard import _StubAgent

    agent = _StubAgent(raise_in=())  # no last_served_reasoning_effort attribute
    result = finalize_turn(
        agent,
        final_response="done",
        api_call_count=1,
        interrupted=False,
        failed=False,
        messages=[{"role": "user", "content": "q"},
                  {"role": "assistant", "content": "done"}],
        conversation_history=None,
        effective_task_id="task-1",
        turn_id="turn-1",
        user_message="q",
        original_user_message="q",
        _should_review_memory=False,
        _turn_exit_reason="text_response(stop)",
    )
    assert result["served_reasoning_effort"] is None
