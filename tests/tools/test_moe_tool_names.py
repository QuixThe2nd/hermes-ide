"""Rename contract: the MoE consultation tools resolve under their new names only.

Goes through the real registry + toolset resolution (``model_tools`` built-in
discovery, ``TOOLSETS``/``_HERMES_CORE_TOOLS``, ``get_tool_definitions`` and
``handle_function_call``): both new names are exposed and callable; both
retired names are neither registered nor dispatchable. The only deliberate
occurrences of the old names in the tree are the absence assertions below.
"""

import json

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
