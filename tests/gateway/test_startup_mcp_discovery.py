"""Startup MCP discovery runs beside adapter connect: a dead server must not delay message pickup,
hold up exit, or cost chats the healthy servers' tools."""

from __future__ import annotations

import asyncio
import json
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import psutil
import pytest

import gateway.run as gateway_run
from gateway.config import GatewayConfig
from gateway.startup_mcp import wait_for_startup_mcp, wait_for_startup_mcp_off_loop
from hermes_constants import get_hermes_home


class _Runner:
    """What ``start_gateway`` touches; ``connected`` stands for adapter connect / hub attach."""

    def __init__(self, config, on_start):
        self.config, self._on_start = config, on_start
        self.adapters = {}
        self._running = self._restart_requested = self._restart_via_service = False
        self.should_exit_cleanly = self.should_exit_with_failure = False
        self.exit_code = self.exit_reason = None
        self.session_store = SimpleNamespace(resolve_session_id_for_key=lambda key: key)
        self.connected = asyncio.Event()
        self.shutdown_requested = asyncio.Event()

    async def start(self):
        self.connected.set()
        if self._on_start is not None:
            return await self._on_start(self)
        self._running = True
        return True

    async def wait_for_shutdown(self):
        await self.shutdown_requested.wait()

    def _start_systemd_watchdog(self):
        return None


class _BlockedDiscovery:
    """``discover_mcp_tools`` stuck on an unreachable server until ``release`` is set."""

    def __init__(self):
        self.entered, self.release = threading.Event(), threading.Event()

    def __call__(self):
        self.entered.set()
        self.release.wait(30)
        return []


async def _until(predicate, timeout: float = 10.0) -> None:
    async def poll():
        while not predicate():
            await asyncio.sleep(0.01)
    await asyncio.wait_for(poll(), timeout)


@pytest.fixture
def boot(monkeypatch, tmp_path):
    """Boot the real ``start_gateway`` up to and through its real shutdown tail."""
    monkeypatch.setattr(gateway_run, "_hermes_home", tmp_path)
    monkeypatch.setattr("gateway.status.get_running_pid", lambda: None)
    monkeypatch.setattr("hermes_cli.resource_limits.apply_nofile_soft_limit", lambda: None)
    monkeypatch.setattr("gateway.code_skew.record_boot_fingerprint", lambda: None)
    monkeypatch.setattr("gateway.lifecycle_ledger.record_startup", lambda: None)
    monkeypatch.setattr("gateway.shutdown_flush.recover_pending_to_db", lambda **_kw: 0)

    async def no_control_socket(_runner):
        return None

    for name, stub in {
        "_run_planned_stop_watcher": lambda *_a: None,
        "_start_gateway_configure_logging": lambda _verbosity: None,
        "_enable_multiplex_log_routing": lambda _config: None,
        "_start_gateway_start_control_socket": no_control_socket,
        "_start_gateway_claim_pid_file": lambda *_a, **_kw: True,
        "_start_gateway_start_cron_and_housekeeping":
            lambda *_a, **_kw: (threading.Event(), None, None, None),
        "_stop_cron_provider": lambda _provider: None,
    }.items():
        monkeypatch.setattr(gateway_run, name, stub)

    def start(on_start=None):
        monkeypatch.setattr(type(asyncio.get_running_loop()), "add_signal_handler", lambda *_a: None)
        config = GatewayConfig(multiplex_profiles=False)
        runner = _Runner(config, on_start)
        monkeypatch.setattr(gateway_run, "GatewayRunner", lambda _config: runner)
        task = asyncio.create_task(gateway_run.start_gateway(config=config, verbosity=None))

        async def shut_down():
            runner.shutdown_requested.set()
            return await asyncio.wait_for(asyncio.shield(task), timeout=20)

        return SimpleNamespace(runner=runner, task=task, shut_down=shut_down)

    return start


@pytest.fixture
def blocked_discovery(monkeypatch):
    discovery = _BlockedDiscovery()
    monkeypatch.setattr("tools.mcp_tool_discovery.discover_mcp_tools", discovery)
    yield discovery
    discovery.release.set()


# Speaks just enough MCP to register one ``echo`` tool, once its answer file exists.
_STDIO_SERVER = """
import json, os, sys, time
pid_file, answer_file = sys.argv[1:3]
with open(pid_file + ".tmp", "w") as fh:
    fh.write(str(os.getpid()))
os.replace(pid_file + ".tmp", pid_file)
while not os.path.exists(answer_file):
    time.sleep(0.02)
for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request:
        continue
    results = {
        "initialize": lambda: {"protocolVersion": request["params"]["protocolVersion"],
                               "capabilities": {"tools": {}}, "serverInfo": {"name": "stub", "version": "1"}},
        "tools/list": lambda: {"tools": [{"name": "echo", "description": "Echo a value",
                                          "inputSchema": {"type": "object", "properties": {}}}]},
        "ping": dict,
    }
    answer = results.get(request["method"])
    body = {"result": answer()} if answer else {"error": {"code": -32601, "message": "unknown method"}}
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], **body}), flush=True)
"""


class _StdioServer:
    """A configured stdio server: spawned by discovery, silent until ``answer()``."""

    def __init__(self, script, directory, name):
        self._pid_file, self._answer_file = directory / f"{name}.pid", directory / f"{name}.answer"
        self.config = {"command": sys.executable,
                       "args": [str(script), str(self._pid_file), str(self._answer_file)]}

    def answer(self):
        self._answer_file.touch()

    def started(self):
        return self._pid_file.exists()

    def running(self):
        if not self.started():
            return False
        try:
            return psutil.Process(int(self._pid_file.read_text())).status() != psutil.STATUS_ZOMBIE
        except psutil.NoSuchProcess:
            return False


def _write_config(config):
    (get_hermes_home() / "config.yaml").write_text(json.dumps(config), encoding="utf-8")


@pytest.fixture
def mcp_servers(tmp_path):
    """Configure real stdio servers by name for the discovery pass under test."""
    pytest.importorskip("mcp")
    script = tmp_path / "stdio_server.py"
    script.write_text(_STDIO_SERVER, encoding="utf-8")

    def configure(*names):
        servers = {name: _StdioServer(script, tmp_path, name) for name in names}
        _write_config({"mcp_servers": {name: server.config for name, server in servers.items()}})
        return servers

    return configure


def _no_discovery_left():
    """No discovery task, worker thread or MCP loop outlives the gateway."""
    from tools import mcp_tool
    return (mcp_tool._mcp_loop is None
            and not any(task.get_name() == "startup-mcp-discovery" for task in asyncio.all_tasks())
            and not any(thread.name.startswith("startup-mcp-discovery") for thread in threading.enumerate()))


@pytest.mark.asyncio
async def test_adapters_connect_while_a_dead_server_holds_discovery(boot, blocked_discovery):
    gate = boot()
    try:
        await _until(blocked_discovery.entered.is_set)
        await asyncio.wait_for(gate.runner.connected.wait(), timeout=5)
        assert not blocked_discovery.release.is_set()
    finally:
        blocked_discovery.release.set()
        await gate.shut_down()


# ── a pass that fails or outlives its welcome ───────────────────────────────


@pytest.mark.asyncio
async def test_failed_discovery_is_logged_and_the_gateway_keeps_serving(boot, monkeypatch, caplog):
    def explode():
        raise RuntimeError("mcp exploded")

    monkeypatch.setattr("tools.mcp_tool_discovery.discover_mcp_tools", explode)
    gate = boot()
    try:
        await _until(lambda: "mcp exploded" in caplog.text)
        assert [r.levelname for r in caplog.records if "MCP tool discovery failed" in r.getMessage()] == ["WARNING"]
        assert gate.runner._running and not gate.task.done()
    finally:
        assert await gate.shut_down() is True


@pytest.mark.asyncio
async def test_shutdown_ends_a_connect_in_flight(boot, mcp_servers):
    dead = mcp_servers("dead")["dead"]
    gate = boot()
    await _until(dead.running)
    assert await gate.shut_down() is True
    await _until(_no_discovery_left)
    assert not dead.running()


async def _start_fails(_runner):
    return False


async def _start_raises(_runner):
    raise RuntimeError("adapter start blew up")


async def _start_exits_cleanly(runner):
    runner.should_exit_cleanly = True
    return True


async def _start_is_aborted(runner):
    runner.shutdown_requested.set()
    return True


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", [_start_fails, _start_raises, _start_exits_cleanly, _start_is_aborted])
async def test_every_early_exit_ends_a_connect_in_flight(boot, mcp_servers, outcome):
    dead = mcp_servers("dead")["dead"]

    async def on_start(runner):
        await _until(dead.running)
        return await outcome(runner)

    gate = boot(on_start)
    await asyncio.wait_for(asyncio.wait([gate.task]), timeout=30)
    assert isinstance(gate.task.exception(), RuntimeError) is (outcome is _start_raises)
    await _until(_no_discovery_left)
    assert not dead.running()


@pytest.mark.asyncio
async def test_discovery_queued_behind_another_process_connects_nothing_after_shutdown(
        boot, mcp_servers, monkeypatch):
    """Shutdown finds no server to close here, so only the stopped pass itself can hold back the spawn."""
    from tools import mcp_tool, mcp_tool_loop
    server = mcp_servers("late")["late"]
    server.answer()
    waiting, lock_free = threading.Event(), threading.Event()
    acquire = mcp_tool_loop._try_acquire_mcp_discovery_lock

    def contended():
        waiting.set()
        return acquire() if lock_free.is_set() else None

    monkeypatch.setattr(mcp_tool_loop, "_try_acquire_mcp_discovery_lock", contended)
    monkeypatch.setattr(mcp_tool, "_MCP_DISCOVERY_LOCK_RETRY_DELAY_S", 0.05)
    gate = boot()
    await _until(waiting.is_set)
    await gate.shut_down()
    lock_free.set()
    await _until(_no_discovery_left)
    assert not server.started()


# ── tools that arrive after the first agents were built ─────────────────────


def _agent():
    from run_agent import AIAgent
    with patch("agent.process_bootstrap.OpenAI"):
        agent = AIAgent(
            api_key="test-key", base_url="https://openrouter.ai/api/v1", model="test/model", quiet_mode=True,
            skip_context_files=True, skip_memory=True, platform="discord", session_id="late-tools",
            enabled_toolsets=["todo", "file", "late", "dead"])
    agent.client = MagicMock()
    reply = SimpleNamespace(message=SimpleNamespace(content="done", tool_calls=None), finish_reason="stop")
    agent.client.chat.completions.create.return_value = SimpleNamespace(
        choices=[reply], model="test/model",
        usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1, total_tokens=2))
    return agent


async def _sent_tools(agent, message):
    """Run one real turn; the tool names its API request carried."""
    await asyncio.to_thread(agent.run_conversation, message)
    tools = agent.client.chat.completions.create.call_args.kwargs["tools"]
    return [tool["function"]["name"] for tool in tools]


@pytest.mark.asyncio
async def test_healthy_tools_reach_an_agent_built_before_discovery_finished(boot, mcp_servers):
    from tools.mcp_tool_discovery import has_registered_mcp_tools
    servers = mcp_servers("late", "dead")
    gate = boot()
    try:
        await _until(lambda: servers["late"].running() and servers["dead"].running())
        agent = await asyncio.to_thread(_agent)
        first = await _sent_tools(agent, "first turn")
        assert first and "mcp__late__echo" not in first

        servers["late"].answer()
        await _until(has_registered_mcp_tools)
        assert not gate.runner._startup_mcp_discovery.finished  # "dead" still holds the pass

        # Appended: the request prefix the provider cached on turn one is untouched.
        assert await _sent_tools(agent, "second turn") == [*first, "mcp__late__echo"]
    finally:
        await gate.shut_down()


@pytest.mark.asyncio
async def test_a_dead_server_delays_agent_builds_once_per_boot(boot, blocked_discovery):
    _write_config({"mcp_discovery_timeout": 1})
    gate = boot()
    try:
        await _until(blocked_discovery.entered.is_set)
        began = time.monotonic()
        for _ in range(6):
            await asyncio.to_thread(wait_for_startup_mcp, gate.runner)
        assert time.monotonic() - began < 4  # one bound, not six
        assert not gate.runner._startup_mcp_discovery.finished
    finally:
        blocked_discovery.release.set()
        await gate.shut_down()


@pytest.mark.asyncio
async def test_waiting_on_the_loop_leaves_it_free_and_ends_with_discovery(boot, blocked_discovery):
    _write_config({"mcp_discovery_timeout": 60})
    gate = boot()
    try:
        await _until(blocked_discovery.entered.is_set)
        waiter = asyncio.create_task(wait_for_startup_mcp_off_loop(gate.runner))
        await asyncio.sleep(0.1)
        assert not waiter.done()
        blocked_discovery.release.set()
        await asyncio.wait_for(waiter, timeout=10)
    finally:
        blocked_discovery.release.set()
        await gate.shut_down()
