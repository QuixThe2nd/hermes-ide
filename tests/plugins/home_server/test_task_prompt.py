import json
import re
import shutil

import pytest

from tests.plugins.home_server.test_tasks import discord_server, go_binary, tasks  # noqa: F401


def test_bridge_availability_is_home_scoped(hermes, go_binary, monkeypatch):
    from hermes_constants import set_hermes_home_override, reset_hermes_home_override
    from plugins.home_server import tasks as engine
    from plugins.home_server.core import save_state

    def channel():
        save_state({"guild_id": "g", "channel_meta": {"tasks": {"id": "c", "kind": 15}}})

    channel()
    binary = engine._cached_binary_path()
    binary.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(go_binary, binary)
    monkeypatch.setenv("PATH", "")
    assert engine.tool_available()
    token = set_hermes_home_override(hermes / "other")
    try:
        channel()
        assert not engine.tool_available()
    finally:
        reset_hermes_home_override(token)
    assert engine.tool_available()


@pytest.fixture()
def session(hermes, monkeypatch):
    """Start a real agent in a home with a recorded tasks channel and no bridge yet."""
    import model_tools
    from hermes_cli import plugins
    from plugins.home_server import tasks as engine
    from plugins.home_server.core import save_state
    from run_agent import AIAgent
    from tools.registry import invalidate_check_fn_cache

    save_state({"guild_id": "g", "channel_meta": {"tasks": {"id": "c", "kind": 15}}})
    monkeypatch.setattr(engine, "_binary_cache", None)
    monkeypatch.setattr("agent.coding_context.build_coding_workspace_block", lambda cwd=None: "Workspace: pinned")
    plugins.discover_plugins(force=True)

    def start(toolsets=("home_server",)):
        invalidate_check_fn_cache()
        model_tools._clear_tool_defs_cache()
        agent = AIAgent(
            api_key="test-key", base_url="https://openrouter.ai/api/v1", model="test/model",
            provider="openrouter", platform="discord", quiet_mode=True, skip_context_files=True,
            skip_memory=True, session_id="task-prompt", enabled_toolsets=list(toolsets),
        )
        return agent

    yield start
    invalidate_check_fn_cache()
    model_tools._clear_tool_defs_cache()


def _advertised(agent):
    """(tool offered to the model, prompt section present) for one session."""
    from agent.system_prompt import build_system_prompt

    return "track_task" in agent.valid_tool_names, "home_server_tasks" in build_system_prompt(agent)


def test_prompt_omits_tasks_when_no_bridge_can_be_built(session, monkeypatch):
    monkeypatch.setenv("PATH", "")
    assert _advertised(session()) == (False, False)


def test_prompt_omits_tasks_when_the_build_fails(session, tmp_path, monkeypatch):
    broken = tmp_path / "bin" / "go"
    broken.parent.mkdir()
    builds = tmp_path / "builds"
    broken.write_text(f"#!/bin/sh\necho x >> '{builds}'\nexit 1\n")
    broken.chmod(0o755)
    monkeypatch.setenv("PATH", str(broken.parent))
    agent = session()
    before = builds.read_text()
    assert _advertised(agent) == (False, False)
    assert builds.read_text() == before  # rendering the prompt never retries the build


def test_first_session_with_go_gets_tool_and_prompt(session, go_binary):
    from plugins.home_server import tasks as engine

    assert not engine._cached_binary_path().exists()
    assert _advertised(session()) == (True, True)


def test_prompt_follows_the_session_tools_not_the_install(session, go_binary):
    assert _advertised(session()) == (True, True)
    assert _advertised(session(toolsets=("file",))) == (False, False)


def test_task_prompt_is_stable_when_the_bridge_disappears(session, go_binary, monkeypatch):
    from agent.system_prompt import build_system_prompt, invalidate_system_prompt
    from plugins.home_server import tasks as engine

    agent = session()
    first = build_system_prompt(agent)
    assert "home_server_tasks" in first
    shutil.rmtree(engine._cached_binary_path().parent)
    monkeypatch.setenv("PATH", "")
    assert build_system_prompt(agent) == first
    # Compression re-renders; the session still carries the tool, so the text stays too.
    invalidate_system_prompt(agent)
    assert _advertised(agent) == (True, True)


def test_calls_shown_in_the_prompt_fit_the_schema():
    from plugins.home_server import tasks as engine

    fields = engine._TOOL_SCHEMA["parameters"]["properties"]
    shown = {name: [json.loads(example) for example in re.findall(name + r"=(\{.*?\})", engine._TASKS_PROMPT)]
             for name in ("wake", "updates")}
    assert all(shown.values())
    for name, examples in shown.items():
        assert set().union(*examples) <= set(fields[name]["properties"])
    for name in ("action", "task_type"):
        assert set(re.findall(name + r'="(\w+)"', engine._TASKS_PROMPT)) <= set(fields[name]["enum"])
