"""``delegate_agent(action="stop")`` ends a background lane that runs inside this process.

Lanes that run in a service of their own are covered by ``tests/gateway/test_overlap_goal_runs.py``.
"""

from __future__ import annotations

import json
import queue
import sys
import threading
import time
from types import SimpleNamespace

import psutil
import pytest

from tools import async_delegation as ad
from tools import delegate_lane_specs as specs
from tools import delegate_lane_tool as lanes
from tools import delegate_tool, delegate_tool_registry
from tools import delegate_tool_omp as omp
from tools.agent_dispatch_context import bound_agent_dispatch_context
from tools.delegate_tool import delegate_agent
from tools.process_registry import process_registry

# Does half of the work, says so and goes on forever, in either mode the lanes use.
_OMP = f"#!{sys.executable}\n" + """
import json, os, pathlib, sys, time
def emit(frame):
    print(json.dumps(frame), flush=True)
if "rpc" in sys.argv:
    emit({"type": "ready"})
    command = json.loads(sys.stdin.readline())
    emit({"id": command["id"], "type": "response", "success": True, "data": {"goal": {"status": "active"}}})
emit({"type": "turn_start"})
emit({"type": "turn_end", "message": {
    "role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": "Half of it is built."}]}})
pid = pathlib.Path("omp.pid")
pid.with_suffix(".new").write_text(str(os.getpid()))
pid.with_suffix(".new").rename(pid)
time.sleep(60)
"""


@pytest.fixture(autouse=True)
def _clean_rail(monkeypatch):
    monkeypatch.setattr(ad, "_omitted_default_delivery_supported", lambda: True)
    ad._reset_for_tests()
    yield
    ad._reset_for_tests()
    while not process_registry.completion_queue.empty():
        process_registry.completion_queue.get_nowait()


def _wait_for(condition, seconds=20):
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "condition not reached"
        time.sleep(0.05)


def _configure(monkeypatch, **config):
    monkeypatch.setattr(specs, "_cfg", lambda: config)
    monkeypatch.setattr(lanes, "_cfg", lambda: config)
    monkeypatch.setattr(omp, "_cfg", lambda: config)


def _start(parent, lane, workdir) -> str:
    with bound_agent_dispatch_context(parent):
        started = json.loads(lanes.delegate_lane(lane, "Build the widget", str(workdir)))
    assert started["status"] == "dispatched", started
    return started["delegation_id"]


def _assert_stopped_once(delegation: str) -> None:
    event = process_registry.completion_queue.get(timeout=20)
    assert (event["delegation_id"], event["status"], event["error"]) == (delegation, "interrupted", "interrupted")
    assert "Half of it is built." in event["summary"]
    with pytest.raises(queue.Empty):
        process_registry.completion_queue.get(timeout=1)


def _with_real_run(monkeypatch) -> None:
    """The suite's guard replaces ``subprocess.run``, which the lane takes for a test's stand-in for omp."""
    monkeypatch.setattr(omp.subprocess.run, "__module__", "subprocess")


@pytest.mark.parametrize("lane", ["reverse_engineer", "backend_dev"], ids=["goal", "print-mode"])
def test_stop_ends_the_omp_of_an_in_process_lane(monkeypatch, tmp_path, lane):
    binary, secrets, workdir = tmp_path / "omp", tmp_path / "omp.env", tmp_path / "work"
    binary.write_text(_OMP, encoding="utf-8")
    binary.chmod(0o755)
    secrets.write_text("LITELLM_API_KEY=test-key\n", encoding="utf-8")
    workdir.mkdir()
    _configure(
        monkeypatch, omp={"binary": str(binary), "secrets_file": str(secrets)},
        lanes={lane: {"harness": "omp", "models": ["provider/model"], "soul": "", "mcp": None}})
    monkeypatch.setattr(omp, "caller_killed_service_cgroup", lambda: None)
    _with_real_run(monkeypatch)
    parent = SimpleNamespace(session_id="conversation")

    delegation = _start(parent, lane, workdir)
    _wait_for((workdir / "omp.pid").exists)
    pid = int((workdir / "omp.pid").read_text())
    try:
        reply = json.loads(delegate_agent(action="stop", subagent_id=delegation, parent_agent=parent))
        assert reply["status"] == "interrupt_requested"
        _assert_stopped_once(delegation)
        assert not psutil.pid_exists(pid)
    finally:
        if psutil.pid_exists(pid):
            psutil.Process(pid).kill()


@pytest.mark.parametrize("code,ending", [
    ("print('Größe'); sys.exit(3)", (3, "Größe\n", "")),
    ("print('half', flush=True); print('why', file=sys.stderr, flush=True); time.sleep(60)", "timed out"),
], ids=["ends-by-itself", "too-slow"])
def test_inline_run_goes_on_until_it_ends_or_its_time_is_up(monkeypatch, tmp_path, code, ending):
    """Nobody can stop it by its id, and it ignores an interrupt as it always has."""
    from tools.interrupt import clear_current_thread_interrupt, set_interrupt

    _with_real_run(monkeypatch)
    monkeypatch.setattr(omp, "caller_killed_service_cgroup", lambda: None)
    argv = [sys.executable, "-X", "utf8", "-c", f"import sys, time; time.sleep(1); {code}"]
    set_interrupt(True)
    try:
        if ending == "timed out":
            with pytest.raises(omp.subprocess.TimeoutExpired, match="timed out after 3 seconds"):
                omp._run_omp_process(argv, tmp_path, {}, timeout_seconds=3)
        else:
            completed = omp._run_omp_process(argv, tmp_path, {}, timeout_seconds=30)
            assert (completed.returncode, completed.stdout, completed.stderr) == ending
            assert completed.pid
    finally:
        clear_current_thread_interrupt()


def test_stopped_run_that_does_not_heed_its_signal_is_killed_and_keeps_its_output(monkeypatch, tmp_path):
    _with_real_run(monkeypatch)
    ready = tmp_path / "ready"
    code = ("import pathlib, signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
            "print('Größe', flush=True); pathlib.Path('ready').touch(); time.sleep(60)")
    completed = omp._run_in_process([sys.executable, "-X", "utf8", "-c", code], tmp_path, {}, 0, ready.exists)
    assert (completed.stdout, completed.interrupted, completed.stopped) == ("Größe\n", True, True)
    assert not psutil.pid_exists(completed.pid)


class _Child:
    """A subagent that works until it is told to stop."""

    _delegate_role = "leaf"

    def __init__(self, subagent_id: str, before_it_is_known=lambda: None):
        self._subagent_id, self._before_it_is_known = subagent_id, before_it_is_known
        self.told = threading.Event()

    @property
    def _delegate_depth(self):
        self._before_it_is_known()  # read while the child is being registered
        return 1

    def hard_interrupt(self, message=None):
        self.told.set()

    def close(self):
        self.told.set()

    def run_conversation(self, **_kwargs):
        stopped = self.told.wait(30)
        return {
            "final_response": "Operation interrupted.", "interrupted": stopped,
            "messages": [{"role": "assistant", "content": "Half of it is built."}]}


@pytest.fixture
def subagent_lane(monkeypatch, tmp_path):
    """Starts a lane that runs the given child. Its fallback model must never be asked."""
    def start(child, conversation):
        def build(**_kwargs):
            assert child not in built, "the lane started again"
            built.append(child)
            return child

        built = []
        monkeypatch.setattr(delegate_tool, "_build_child_agent", build)
        parent = SimpleNamespace(session_id=conversation, _delegate_depth=0, _active_children=[])
        return parent, _start(parent, "backend_dev", tmp_path)

    _configure(monkeypatch, lanes={"backend_dev": {
        "harness": "subagent", "models": ["provider/model", "provider/fallback"], "soul": "", "reviewer": ""}})
    credentials = dict.fromkeys(("provider", "base_url", "api_key", "api_mode", "command", "args"))
    monkeypatch.setattr(
        delegate_tool, "_resolve_delegation_credentials", lambda *_args: {**credentials, "model": "provider/model"})
    return start


def test_stop_ends_the_subagent_of_its_lane_and_no_other(subagent_lane):
    child, other = _Child("child"), _Child("other")
    parent, delegation = subagent_lane(child, "conversation")
    _wait_for(lambda: "child" in delegate_tool_registry._active_subagents)
    subagent_lane(other, "another conversation")
    _wait_for(lambda: "other" in delegate_tool_registry._active_subagents)
    try:
        delegate_agent(action="stop", subagent_id=delegation, parent_agent=parent)
        _assert_stopped_once(delegation)
        assert not other.told.is_set()
    finally:
        other.told.set()
    assert process_registry.completion_queue.get(timeout=20)["delegation_id"] != delegation


def test_stop_reaches_a_subagent_the_lane_is_still_starting(subagent_lane):
    starting, stopped = threading.Event(), threading.Event()

    def before_it_is_known():
        starting.set()
        assert stopped.wait(20)

    parent, delegation = subagent_lane(_Child("child", before_it_is_known), "conversation")
    assert starting.wait(20)
    delegate_agent(action="stop", subagent_id=delegation, parent_agent=parent)
    stopped.set()
    _assert_stopped_once(delegation)
