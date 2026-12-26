"""One gateway's process registry, running in its own real process.

Checkpoint ownership is a (pid, start time) pair, so two gateways cannot share one test
process. ``GatewayProcess`` starts this module as a child and drives it with JSON lines.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import traceback
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]


class GatewayProcess:
    def __init__(self, env: dict[str, str]):
        self._child = subprocess.Popen(
            [sys.executable, "-m", "tests.gateway.overlap_gateway_process"], cwd=_REPO_ROOT, env=env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8")
        self.pid = self._child.pid

    def send(self, op: str, **kwargs) -> None:
        self._child.stdin.write(json.dumps([op, kwargs]) + "\n")
        self._child.stdin.flush()

    def reply(self):
        reply = json.loads(self._child.stdout.readline() or '{"error": "gateway process died"}')
        assert "error" not in reply, reply["error"]
        return reply["result"]

    def call(self, op: str, **kwargs):
        self.send(op, **kwargs)
        return self.reply()

    def die(self) -> None:
        self._child.kill()
        self._child.wait(timeout=30)
        self._child.stdin.close()
        self._child.stdout.close()


def _registry():
    from tools.process_registry import process_registry
    return process_registry


def _spawn(command: str, task_id: str = "") -> dict:
    session = _registry().spawn_local(command, task_id=task_id)
    return {"id": session.id, "pid": session.pid}


def _register_harness(unit: str, pid: int | None) -> str:
    """What a coding lane does once *unit* runs; systemd may not have named its main *pid* yet."""
    from tools.harness_persist import register_surviving_harness
    return register_surviving_harness(command="run", pid=pid, unit=unit, cwd=os.environ["HOME"])


def _write_checkpoint(home: str = "") -> None:
    """Write this gateway's own checkpoint, or that of the profile it serves from *home*."""
    from contextlib import nullcontext

    from gateway.run import _profile_runtime_scope

    with _profile_runtime_scope(Path(home), {}) if home else nullcontext():
        _registry()._write_checkpoint()


def _run_lane(workdir: str) -> str:
    """Start a coding run the way a background lane does when the gateway is a systemd service."""
    from tools import async_delegation, delegate_tool_omp

    delegate_tool_omp.caller_killed_service_cgroup = lambda: "/system.slice/gateway.service"

    def _runner() -> dict:
        completed = delegate_tool_omp._run_omp_process(
            [sys.executable, "-c", "import time; time.sleep(600)"], Path(workdir), dict(os.environ), timeout_seconds=0)
        return {"status": "completed" if completed.returncode == 0 else "error", "summary": completed.stdout}

    return async_delegation.dispatch_async_delegation(
        goal="lane", context=None, toolsets=None, role="leaf", model=None, session_key="", runner=_runner)["status"]


def _interrupt_all() -> int:
    from tools.async_delegation import interrupt_all
    return interrupt_all("shutdown")


def _agent_that_owns(task_id: str):
    from agent.turn_context import _bind_turn_identity
    from run_agent import AIAgent

    agent = AIAgent(api_key="test", base_url="http://127.0.0.1:9/v1", provider="openai-compat", model="test",
                    enabled_toolsets=[], quiet_mode=True, skip_context_files=True, skip_memory=True)
    _bind_turn_identity(agent, task_id, None, None, None, None)
    return agent


def _start_multiplexer() -> list[str]:
    """Run a multiplexer's real startup until it has recovered its processes; returns those it tracks."""
    import asyncio
    import tempfile
    from unittest.mock import AsyncMock

    import hermes_cli.plugins
    from agent.secret_scope import set_multiplex_active
    from tests.gateway.test_startup_restart_race import make_startup_runner

    class _Recovered(Exception):
        pass

    async def _run() -> None:
        runner = make_startup_runner(Path(tempfile.mkdtemp(dir=os.environ["HOME"])))
        runner.config.multiplex_profiles = True
        set_multiplex_active(True)
        # Sessions of the previous run are the next thing startup recovers.
        runner._recover_previous_run_sessions = AsyncMock(side_effect=_Recovered)
        try:
            await runner.start()
        except _Recovered:
            return
        raise AssertionError("startup ended before it recovered anything")

    hermes_cli.plugins.discover_plugins = lambda: None
    asyncio.run(_run())
    return _OPS["running"]()


def _stop(phased: bool = False, drain_times_out: bool = False, idle_agent_task: str = "",
          multiplex: bool = False) -> None:
    """Run the gateway's whole stop, exactly as its shutdown does."""
    import asyncio
    import threading
    from unittest.mock import MagicMock

    from agent.secret_scope import set_multiplex_active
    from gateway.run_shutdown import GatewayShutdownMixin
    from tests.gateway.restart_test_helpers import make_restart_runner

    async def _run() -> None:
        runner, _adapter = make_restart_runner()
        runner.config.multiplex_profiles = multiplex
        set_multiplex_active(multiplex)
        if drain_times_out:
            stuck = MagicMock()
            stuck.interrupt.side_effect = lambda *_a, **_k: runner._running_agents.clear()
            runner._running_agents, runner._restart_drain_timeout = {"session": stuck}, 0.0
        if idle_agent_task:
            runner._agent_cache_lock = threading.Lock()
            runner._agent_cache = {"session": _agent_that_owns(idle_agent_task)}
        await (GatewayShutdownMixin._stop_impl(runner) if phased else runner.stop())

    asyncio.run(_run())


def _hub_state_path() -> str:
    from plugins.platforms.discord.hub import default_socket_path
    return str(default_socket_path().parent / "hub-overlap-successors.json")


_OPS = {
    "recover": lambda: _registry().recover_from_checkpoint(),
    "register_harness": _register_harness,
    "write_checkpoint": _write_checkpoint,
    "running": lambda: sorted(s["session_id"] for s in _registry().list_sessions() if s["status"] == "running"),
    "kill": lambda session_id: _registry().kill_process(session_id)["status"],
    "kill_all": lambda task_id: _registry().kill_all(task_id),
    "spawn": _spawn,
    "run_lane": _run_lane,
    "interrupt_all": _interrupt_all,
    "stop": _stop,
    "start_multiplexer": _start_multiplexer,
    "hub_state_path": _hub_state_path,
}


def _serve() -> None:
    # Keep the reply stream clean: whatever the gateway prints goes to stderr.
    replies = os.fdopen(os.dup(1), "w", encoding="utf-8")
    os.dup2(2, 1)
    for line in sys.stdin:
        op, kwargs = json.loads(line)
        try:
            reply = {"result": _OPS[op](**kwargs)}
        except Exception:
            reply = {"error": traceback.format_exc()}
        replies.write(json.dumps(reply) + "\n")
        replies.flush()


if __name__ == "__main__":
    _serve()
