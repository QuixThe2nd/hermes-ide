"""Rename contract + fan-out routing for the MoE consultation tools.

Rename contract: goes through the real registry + toolset resolution
(``model_tools`` built-in discovery, ``TOOLSETS``/``_HERMES_CORE_TOOLS``,
``get_tool_definitions`` and ``handle_function_call``): both new names are
exposed and callable; both retired names are neither registered nor
dispatchable. The only deliberate occurrences of the old names in the tree
are the absence assertions below.

Routing: ``tests/tools/test_moa_tool.py`` replaces ``_run_references_parallel``,
so only the tests below exercise the real chain — config.yaml preset →
``resolve_runtime_provider`` slot resolution → parallel fan-out → the outermost
model call (``agent.moa_loop.call_llm``, the binding production reads). They
prove every configured slot reaches the LiteLLM endpoint under its own exact
model name, key and transport, and that a failed slot is reported failed and
never retried under a different model name.
"""

import json
from collections import Counter
from types import SimpleNamespace

import pytest

NEW_NAMES = ("delegate_moe_answerers", "delegate_moe_debaters")
OLD_NAMES = ("moa_ask", "moa_debate")


@pytest.fixture
def configured_moa(monkeypatch):
    config = {
        "moa": {
            "default_preset": "homelab",
            "presets": {
                "homelab": {
                    "enabled": True,
                    "reference_models": [
                        {"provider": "xai-oauth", "model": "grok-4.5"},
                        {"provider": "minimax-oauth", "model": "minimax-m3"},
                    ],
                }
            },
        }
    }
    monkeypatch.setattr("hermes_cli.config.load_config", lambda: config)
    return config


def test_moe_tools_exposed_and_callable_old_names_absent(configured_moa):
    import model_tools  # importing runs the real built-in tool discovery
    from tools.registry import registry
    from toolsets import _HERMES_CORE_TOOLS, resolve_toolset

    # Registered under the new names, in the moa toolset and the core bundle.
    for name in NEW_NAMES:
        entry = registry.get_entry(name)
        assert entry is not None, name
        assert entry.toolset == "moa"
        assert name in _HERMES_CORE_TOOLS
        assert name in resolve_toolset("moa")
        assert entry.schema["name"] == name
        assert entry.schema["parameters"]["required"] == ["question"]

    # Exposed through the real toolset-resolution path.
    exposed = {
        definition["function"]["name"]
        for definition in model_tools.get_tool_definitions(quiet_mode=True)
    }
    for name in NEW_NAMES:
        assert name in exposed
    for name in OLD_NAMES:
        assert name not in exposed

    # Callable end to end: the real handler rejects an empty question without
    # any model call, proving dispatch reached it.
    for name in NEW_NAMES:
        result = json.loads(model_tools.handle_function_call(name, {"question": "   "}))
        assert result["success"] is False
        assert "question" in result["error"].lower()

    # Old names are neither registered nor dispatchable (no aliases).
    for name in OLD_NAMES:
        assert registry.get_entry(name) is None
        assert name not in _HERMES_CORE_TOOLS
        assert name not in resolve_toolset("moa")
        result = json.loads(model_tools.handle_function_call(name, {"question": "q"}))
        assert "error" in result


# ---------------------------------------------------------------------------
# Fan-out routing over a real config.yaml (four custom:litellm slots).
# ---------------------------------------------------------------------------

_LITELLM_BASE_URL = "http://litellm.test/v1"
_LITELLM_API_KEY = "test-litellm-key"  # dummy; the fake never does network I/O
_LINEUP_MODELS = ("hermes-astra", "hermes-fable", "hermes-kimi", "hermes-kimi-k3")


def _lineup_config_yaml() -> str:
    slots = "\n".join(
        f"        - provider: custom:litellm\n          model: {model}"
        for model in _LINEUP_MODELS
    )
    # Pin a context window per slot so context-length resolution stays
    # config-only (agent.model_metadata step 0) and never probes the endpoint.
    overrides = "\n".join(
        f"    {model}:\n      context_window: 200000" for model in _LINEUP_MODELS
    )
    return f"""
moa:
  default_preset: lineup
  presets:
    lineup:
      reference_models:
{slots}
providers:
  litellm:
    api: {_LITELLM_BASE_URL}
    key_env: LITELLM_API_KEY
    transport: codex_responses
model_overrides:
  custom:litellm:
{overrides}
""".strip()


@pytest.fixture
def litellm_lineup(monkeypatch, tmp_path):
    """Real config.yaml + runtime resolution; only the outermost model call is fake."""
    home = tmp_path / ".hermes"
    home.mkdir()
    (home / "config.yaml").write_text(_lineup_config_yaml(), encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("LITELLM_API_KEY", _LITELLM_API_KEY)

    from agent import moa_loop

    # Process-global caches: replace so no other test's resolution leaks in.
    monkeypatch.setattr(moa_loop, "_runtime_cache", {})
    monkeypatch.setattr(moa_loop, "_preset_cache", {})

    state = SimpleNamespace(calls=[], fail=set())

    def fake_call_llm(task=None, **kwargs):
        user_text = "\n".join(
            str(m.get("content") or "")
            for m in (kwargs.get("messages") or [])
            if m.get("role") == "user"
        )
        # Critique prompts embed the VERDICT: response contract; proposals don't.
        round_name = "critique" if "VERDICT:" in user_text else "proposal"
        model = kwargs.get("model")
        state.calls.append(
            {
                "task": task,
                "round": round_name,
                "provider": kwargs.get("provider"),
                "model": model,
                "base_url": kwargs.get("base_url"),
                "api_key": kwargs.get("api_key"),
                "api_mode": kwargs.get("api_mode"),
            }
        )
        if model in state.fail:
            raise RuntimeError(f"{model} exploded")
        if round_name == "critique":
            text = "VERDICT: ANSWER_A | agree | low | none\nWOULD_ADOPT: NONE\nMANIPULATION: none"
        else:
            text = f"advice from {model}"
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=text))],
            usage=None,
        )

    monkeypatch.setattr(moa_loop, "call_llm", fake_call_llm)
    return state


def _configured_lineup() -> list[str]:
    """The reference model names as the config loader actually resolves them."""
    from hermes_cli.config import load_config

    preset = load_config()["moa"]["presets"]["lineup"]
    return [str(slot["model"]) for slot in preset["reference_models"]]


def _assert_litellm_wire(calls) -> None:
    for call in calls:
        assert call["task"] == "moa_reference"
        assert call["provider"] == "custom:litellm"
        assert call["base_url"] == _LITELLM_BASE_URL
        assert call["api_key"] == _LITELLM_API_KEY
        assert call["api_mode"] == "codex_responses"


def test_moe_answerers_send_each_configured_model_to_litellm(litellm_lineup):
    import model_tools

    result = json.loads(
        model_tools.handle_function_call(
            "delegate_moe_answerers", {"question": "tabs or spaces?"}
        )
    )

    configured = _configured_lineup()
    assert result["success"] is True
    assert result["partial"] is False
    assert [a["model"] for a in result["advisors"]] == configured
    assert [a["status"] for a in result["advisors"]] == ["ok"] * len(configured)

    # Every configured model was called exactly once, and nothing else was called.
    assert Counter(c["model"] for c in litellm_lineup.calls) == Counter(
        {model: 1 for model in configured}
    )
    _assert_litellm_wire(litellm_lineup.calls)


def test_moe_debaters_send_each_configured_model_in_both_rounds(litellm_lineup):
    import model_tools

    result = json.loads(
        model_tools.handle_function_call(
            "delegate_moe_debaters", {"question": "rewrite or refactor?"}
        )
    )

    configured = _configured_lineup()
    assert result["success"] is True
    assert result["rounds_completed"] == 2
    assert [a["model"] for a in result["advisors"]] == configured
    assert [a["status"] for a in result["advisors"]] == ["ok"] * len(configured)
    assert len(result["critiques"]) == len(configured)

    for round_name in ("proposal", "critique"):
        round_calls = [c for c in litellm_lineup.calls if c["round"] == round_name]
        assert Counter(c["model"] for c in round_calls) == Counter(
            {model: 1 for model in configured}
        ), round_name
    _assert_litellm_wire(litellm_lineup.calls)


def test_moe_answerers_failed_slot_is_reported_and_never_rerouted(litellm_lineup):
    import model_tools

    failing = _configured_lineup()[2]
    litellm_lineup.fail.add(failing)

    result = json.loads(
        model_tools.handle_function_call(
            "delegate_moe_answerers", {"question": "tabs or spaces?"}
        )
    )

    configured = _configured_lineup()
    assert result["success"] is True
    assert result["partial"] is True
    by_model = {a["model"]: a["status"] for a in result["advisors"]}
    assert by_model == {
        model: ("failed" if model == failing else "ok") for model in configured
    }

    # The failed model was attempted once, under its own name; no call escaped
    # the configured lineup (no retry/fallback under a different model name).
    assert Counter(c["model"] for c in litellm_lineup.calls) == Counter(
        {model: 1 for model in configured}
    )
    _assert_litellm_wire(litellm_lineup.calls)
