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


def _act_as_service() -> None:
    from tools import delegate_tool_omp, harness_persist
    for module in (delegate_tool_omp, harness_persist):
        module.caller_killed_service_cgroup = lambda: "/system.slice/gateway.service"


def _enter_chat(chat: str, profile: str = "main") -> list:
    from gateway.session_context import set_session_vars
    return set_session_vars(platform="discord", chat_type="dm", chat_id=chat, user_id="u1",
                            session_key=f"agent:{profile}:discord:dm:{chat}")


def _agent_of(chat: str):
    """What delegations read of the agent that holds the conversation of *chat*."""
    from types import SimpleNamespace
    return SimpleNamespace(session_id=f"conversation-{chat}")


def _start_in_chat(start, chat: str, home: str = "") -> dict:
    """The reply to *start*, a call the model makes to begin work, in a Discord chat of the default
    profile or of the one at *home*."""
    from contextlib import nullcontext

    from gateway.run import _profile_runtime_scope
    from gateway.session_context import clear_session_vars
    from tools import async_delegation, workstart_bridge
    from tools.agent_dispatch_context import bound_agent_dispatch_context

    _act_as_service()
    # Go helpers decide this and word the reply. Compiling them into every temporary home takes seconds.
    async_delegation._omitted_default_delivery_supported = lambda: True
    workstart_bridge._invoke = lambda *_args: None
    with _profile_runtime_scope(Path(home)) if home else nullcontext():
        tokens = _enter_chat(chat, Path(home).name if home else "main")
        try:
            with bound_agent_dispatch_context(_agent_of(chat)):
                return json.loads(start())
        finally:
            clear_session_vars(tokens)


def _dispatch_lane(task: str, workdir: str, chat: str = "123", home: str = "", timeout_seconds: int = 0) -> dict:
    from tools.delegate_lane_tool import delegate_lane
    return _start_in_chat(
        lambda: delegate_lane("backend_dev", task, workdir, timeout_seconds=timeout_seconds), chat, home)


def _dispatch_claude(task: str, workdir: str, chat: str = "123", home: str = "", timeout_seconds: int = 0) -> dict:
    from tools.delegate_tool import _delegate_agent_handler
    call = {"backend": "claude", "goal": task, "workdir": workdir, "timeout_seconds": timeout_seconds}
    return _start_in_chat(lambda: _delegate_agent_handler(call), chat, home)


def _control(action: str, chat: str = "123", subagent_id: str = "") -> dict:
    """The reply to the delegate_agent call with which the model in *chat* lists or stops its runs."""
    from tools.delegate_tool import delegate_agent
    return json.loads(delegate_agent(action=action, subagent_id=subagent_id, parent_agent=_agent_of(chat)))


def _run_inline_harness(argv: list[str], workdir: str, home: str = "") -> None:
    """A coding run no delegation stands for: its caller waits for it inside a turn of chat 123, in the
    default profile or in the one at *home*."""
    import threading
    from contextlib import nullcontext

    from gateway.run import _profile_runtime_scope
    from tools import delegate_tool_omp

    def _turn() -> None:
        with _profile_runtime_scope(Path(home)) if home else nullcontext():
            _enter_chat("123", Path(home).name if home else "main")
            delegate_tool_omp._run_omp_process(argv, Path(workdir), dict(os.environ), timeout_seconds=0)

    _act_as_service()
    threading.Thread(target=_turn, daemon=True).start()


def _serve_chats(log: str, profiles: tuple[str, ...] = (), reviewer_reply: str = "",
                 router_return_seconds: float = 1) -> None:
    """Deliver background results from now on, as a gateway does once its platforms are connected.

    *log* gets a line for every turn that a result starts and every message sent to a chat. With
    *profiles* the gateway multiplexes them. *reviewer_reply* stands in for the reviewing model.
    A lane waits *router_return_seconds* before it resumes after a dropped connection."""
    import asyncio
    import threading
    from collections import OrderedDict
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from agent.secret_scope import set_multiplex_active
    from gateway import run_notifications
    from gateway.config import Platform
    from gateway.platforms.event import ProcessingOutcome, settle_replay_completion
    from tests.gateway.restart_test_helpers import RestartTestAdapter, make_restart_runner
    from tools import delegate_tool_omp

    _act_as_service()
    run_notifications._ABANDONED_RUN_LOOK_SECONDS = 0.5
    delegate_tool_omp._ROUTER_RETURN_SECONDS = router_return_seconds
    if reviewer_reply:
        import agent.auxiliary_client
        import agent.moa_loop
        agent.auxiliary_client.call_llm = lambda **_kwargs: reviewer_reply
        agent.moa_loop._slot_runtime = lambda slot: {"provider": slot["provider"], "model": slot["model"]}
        agent.moa_loop._slot_reasoning_config = lambda _slot: None
        agent.moa_loop._extract_text = lambda response: response

    class _Chats(RestartTestAdapter):
        def __init__(self, profile: str):
            super().__init__()
            self._profile = profile

        def _log(self, kind: str, chat: str, text: str) -> None:
            line = json.dumps({"gateway": os.getpid(), "profile": self._profile, "kind": kind, "chat": chat, "text": text})
            with open(log, "a", encoding="utf-8") as out:
                out.write(line + "\n")

        async def handle_message(self, event) -> None:
            self._log("turn", event.source.chat_id, event.text)
            event._gateway_accepted = True
            settle_replay_completion(event, ProcessingOutcome.SUCCESS)  # as the launch of the agent run does

        async def send(self, chat_id, content, reply_to=None, metadata=None):
            self._log("message", chat_id, content)
            return await super().send(chat_id, content, reply_to, metadata)

    async def _run() -> None:
        runner, _adapter = make_restart_runner(_Chats("default"))
        runner.session_store = SimpleNamespace(_ensure_loaded=lambda: None, _entries={})
        # A result is delivered only to a conversation that is still open. All of them are.
        runner._session_db = SimpleNamespace(get_session=AsyncMock(return_value={"ended_at": None}))
        runner._session_source_cache = {}
        runner._completion_delivery_lock = threading.Lock()
        runner._completion_deliveries_inflight = set()
        runner._completion_deliveries_delivered = OrderedDict()
        runner._completion_delivery_retention = 2048
        runner._primary_profile_name = "default"
        runner.config.multiplex_profiles = bool(profiles)
        runner._profile_adapters = {name: {Platform.DISCORD: _Chats(name)} for name in profiles}
        watcher = asyncio.create_task(runner._async_delegation_watcher(interval=0.1))
        while not watcher.done():
            recovered, _registry().pending_watchers = _registry().pending_watchers, []
            for process in recovered:
                # Checks often, so that a notice too many shows up while the test still looks.
                watch = runner._run_process_watcher({**process, "check_interval": 0.5})
                runner._retain_background_task(asyncio.create_task(watch))
            await asyncio.sleep(0.1)

    set_multiplex_active(bool(profiles))
    threading.Thread(target=lambda: asyncio.run(_run()), daemon=True).start()


def _interrupt_all() -> int:
    from tools.async_delegation import interrupt_all
    return interrupt_all("shutdown")


def _interrupt_chat(chat: str) -> int:
    """What /stop, sent in *chat*, does to its background work."""
    from tools.async_delegation import interrupt_for_session
    return interrupt_for_session(session_key=f"agent:main:discord:dm:{chat}", reason="stop_command")


def _delegations() -> list[str]:
    """The delegations a worker of this gateway has begun to wait for; only those can be interrupted."""
    from tools.async_delegation import list_async_delegations
    return [record["delegation_id"] for record in list_async_delegations() if record.get("runner_tid")]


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
    "dispatch_lane": _dispatch_lane,
    "dispatch_claude": _dispatch_claude,
    "control": _control,
    "run_inline_harness": _run_inline_harness,
    "serve_chats": _serve_chats,
    "interrupt_all": _interrupt_all,
    "interrupt_chat": _interrupt_chat,
    "delegations": _delegations,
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
