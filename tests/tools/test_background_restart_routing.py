"""A background command keeps its chat and its completion notice across a gateway restart.

The checkpoint was written when the process was spawned, before the tool recorded who was
waiting for it, so a restart soon after the launch recovered a process that reported to nobody.
"""
import json
import subprocess

import pytest

from gateway.session_context import clear_session_vars, set_session_vars
from tools.process_registry import ProcessRegistry, process_registry
from tools.terminal_tool import _handle_terminal
from tools.terminal_tool_background import yield_to_background_handler

pytestmark = pytest.mark.platforms("linux")


def _launched_in_background():
    result = _handle_terminal(
        {"command": "sleep 60", "background": True, "notify": True, "description": "wait a while"})
    return json.loads(result)["session_id"]


def _yielded_to_background():
    proc = subprocess.Popen(["sleep", "60"], stdout=subprocess.PIPE, text=True, start_new_session=True)
    yield_to_background = yield_to_background_handler(
        command="sleep 60", env_type="local", cwd=None, effective_task_id="t", task_id="t", session_key="k",
        description="wait a while")
    return yield_to_background(proc, "")["yielded_session_id"]


@pytest.mark.parametrize("launch", [_launched_in_background, _yielded_to_background])
@pytest.mark.live_system_guard_bypass  # the killed shell's reparented child must be reaped too
def test_a_restart_right_after_the_launch_keeps_the_completion_notice(launch, monkeypatch):
    monkeypatch.setattr(process_registry, "_is_gateway", True)  # only a gateway's processes pass to the next one
    tokens = set_session_vars(platform="discord", chat_id="42", session_id="s1", session_key="k")
    try:
        session_id = launch()
    finally:
        clear_session_vars(tokens)
    try:
        restarted = ProcessRegistry()
        assert restarted.recover_from_checkpoint() == 1
        session = restarted.get(session_id)
        assert session.notify_on_complete is True
        assert (session.watcher_platform, session.watcher_chat_id) == ("discord", "42")
        assert session.parent_session_id == "s1"
        assert session.description == "wait a while"
        assert [w["session_id"] for w in restarted.pending_watchers] == [session_id]
    finally:
        process_registry.kill_process(session_id)
        assert process_registry.completion_queue.get(timeout=10)["session_id"] == session_id
