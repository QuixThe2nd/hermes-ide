"""Tests for the agent-callable ``restart`` tool (plugins/gateway_restart).

The tool is the ``/restart`` slash command's twin: it queues immediately,
persists the same ``.restart_notify.json`` payload, uses the same
supervisor/container routing, and makes the same ``request_restart(...)``
drain call. The blocked shell/systemctl path still points at this tool.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import gateway.run as gateway_run
from gateway.config import Platform
from gateway.restart import EXTERNAL_GATEWAY_SUPERVISOR_ENV
from gateway.session_context import clear_session_vars, set_session_vars
from tests.gateway.restart_test_helpers import make_restart_runner, make_restart_source

# The block message the terminal/execute_code guards must point at the tool
# with (same drain path as /restart) instead of only "use another shell".
_RESTART_TOOL_MENTION = "`restart` tool"


@pytest.fixture(autouse=True)
def _isolate_hermes_home(tmp_path, monkeypatch):
    """HERMES_HOME + the module-level marker dir isolated to tmp."""
    hermes_home = tmp_path / ".hermes"
    hermes_home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    monkeypatch.setattr(gateway_run, "_hermes_home", tmp_path)
    monkeypatch.delenv("HERMES_CRON_SESSION", raising=False)
    yield hermes_home


@pytest.fixture(autouse=True)
def _unsupervised_env(monkeypatch):
    """Neutral supervisor/container detection (mirrors test_restart_service_detection).

    On a containerized CI runner ``/.dockerenv`` exists and would route every
    case via_service=True regardless of the markers under test.
    """
    monkeypatch.delenv("INVOCATION_ID", raising=False)
    monkeypatch.delenv("XPC_SERVICE_NAME", raising=False)
    monkeypatch.delenv("HERMES_S6_SUPERVISED_CHILD", raising=False)
    monkeypatch.delenv(EXTERNAL_GATEWAY_SUPERVISOR_ENV, raising=False)
    monkeypatch.setattr("gateway.restart.is_container_restart_context", lambda: False)


@pytest.fixture(autouse=True)
def _neutral_source_preflight(monkeypatch):
    """Keep these queue tests independent of checkout drift and git subprocesses."""
    async def _no_warning(runner, source):
        return None

    monkeypatch.setattr(
        "gateway.restart.restart_preflight.warn_before_user_restart", _no_warning
    )


@pytest.fixture(autouse=True)
def _restore_plugin_modules():
    """Drop gateway_restart/plugin-manager modules between tests (quota pattern)."""
    prefixes = ("plugins.gateway_restart", "hermes_cli.plugins")
    saved = {k: m for k, m in sys.modules.items() if k.startswith(prefixes)}
    yield
    for key in list(sys.modules):
        if key.startswith(prefixes):
            del sys.modules[key]
    sys.modules.update(saved)
    for key, mod in saved.items():
        if "." in key:
            parent_name, attr = key.rsplit(".", 1)
            parent = sys.modules.get(parent_name)
            if parent is not None:
                setattr(parent, attr, mod)


class _GatewayLoop:
    """A live event loop on a background thread, standing in for the gateway loop.

    Tool handlers run in a worker thread and must hop onto the gateway event
    loop (request_restart calls asyncio.create_task), so the tests exercise
    the real threadsafe hop rather than calling request_restart inline.
    """

    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self):
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    def close(self):
        self.loop.call_soon_threadsafe(self.loop.stop)
        self._thread.join(timeout=5)
        self.loop.close()


@pytest.fixture
def gateway_loop():
    holder = _GatewayLoop()
    yield holder.loop
    holder.close()


def _live_runner(monkeypatch, gateway_loop, **overrides):
    """A restart runner installed on the live-runner weakref."""
    runner, _adapter = make_restart_runner()
    runner._gateway_loop = gateway_loop
    runner._background_tasks = set()
    runner.request_restart = MagicMock(return_value=True)
    for key, value in overrides.items():
        setattr(runner, key, value)
    monkeypatch.setattr(gateway_run, "_gateway_runner_ref", lambda: runner)
    return runner


def _install_forwardable_newest(monkeypatch, runner, *, pid: int):
    """Attach a live newer generation + hub adapter so the request forwards."""
    import os

    import gateway.overlap_restart as overlap_restart
    from gateway.generations import Generation, GenerationArray
    from gateway.platforms.base import Platform

    array = GenerationArray([
        Generation(pid=os.getpid(), predecessor=0, spawn_seq=1, draining=True),
        Generation(pid=pid, predecessor=os.getpid(), spawn_seq=2, attached=True),
    ])

    async def fixed_array(_runner):
        return array

    monkeypatch.setattr(overlap_restart, "generation_array_for_runner", fixed_array)

    class _ForwardAdapter:
        supports_overlap_restart = True
        _running = True

        async def forward_restart_to_newest(self, **kwargs):
            return {"status": "restarting", "active_agents": 0}

    runner.adapters[Platform.DISCORD] = _ForwardAdapter()


def _bind_session(runner, **kwargs):
    """Bind tool context and seed the runner's cached comeback source."""
    set_session_vars(**kwargs)
    from gateway.config import Platform

    source = make_restart_source(
        chat_id=str(kwargs.get("chat_id") or ""),
        chat_type=str(kwargs.get("chat_type") or "dm"),
        thread_id=kwargs.get("thread_id"),
        platform=Platform(kwargs.get("platform") or Platform.DISCORD),
        user_id=kwargs.get("user_id"),
    )
    runner._cache_session_source(kwargs.get("session_key", ""), source)


# A gateway chat session: platform + chat + session key all bound.
_CHAT_SESSION = {
    "platform": "discord",
    "chat_id": "42",
    "chat_type": "dm",
    "session_key": "chat-42",
}


# ── registration ────────────────────────────────────────────────────────────


def test_register_exposes_restart_tool_on_gateway_toolset():
    from plugins.gateway_restart import register

    registered = {}

    class _Ctx:
        def register_tool(self, **kwargs):
            registered.update(kwargs)

    register(_Ctx())

    assert registered["name"] == "restart"
    assert registered["toolset"] == "gateway"
    assert callable(registered["handler"])
    assert callable(registered["check_fn"])
    assert registered["emoji"] == "♻️"
    schema = registered["schema"]
    assert schema["name"] == "restart"
    # Opt-in restart_hub is the only argument; omitting it does not bounce the hub.
    props = schema["parameters"].get("properties") or {}
    assert set(props) == {"restart_hub"}
    assert props["restart_hub"]["type"] == "boolean"
    assert schema["parameters"]["additionalProperties"] is False


def test_enabled_plugin_survives_saved_discord_toolset_resolution(tmp_path, monkeypatch):
    """A stale plugin-known list must not hide restart from a live Discord gateway."""
    hermes_home = tmp_path / ".hermes"
    (hermes_home / "config.yaml").write_text(
        "plugins:\n  enabled: [gateway_restart]\n", encoding="utf-8",
    )
    runner, _ = make_restart_runner()
    monkeypatch.setattr(gateway_run, "_gateway_runner_ref", lambda: runner)

    from hermes_cli.plugins import discover_plugins
    discover_plugins()
    from hermes_cli.tools_config import _get_platform_tools

    saved_config = {
        "plugins": {"enabled": ["gateway_restart"]},
        "platform_toolsets": {"discord": ["hermes-discord"]},
        "known_plugin_toolsets": {"discord": ["gateway"]},
    }
    enabled = _get_platform_tools(saved_config, "discord", include_default_mcp_servers=False)

    assert "gateway" in enabled
    from model_tools import _clear_tool_defs_cache, get_tool_definitions
    from tools.registry import invalidate_check_fn_cache

    # Earlier CLI-shaped checks in this process may have cached "no runner".
    # This assertion exercises saved-toolset resolution with the live runner above.
    invalidate_check_fn_cache()
    _clear_tool_defs_cache()
    definitions = get_tool_definitions(
        enabled_toolsets=sorted(enabled), quiet_mode=True,
    )
    assert "restart" in {item["function"]["name"] for item in definitions}


def test_schema_describes_immediate_natural_drain():
    from plugins.gateway_restart.tool import RESTART_SCHEMA

    description = RESTART_SCHEMA["description"]
    assert "same path as the /restart slash command" in description
    assert "new instance" in description
    assert "long running turns" in description
    # Spell the removed interaction vocabulary without retaining its wording.
    removed_terms = (
        "con" + "sent",
        "exact" + " word",
        "ping" + "ing",
        "can" + "cellation",
    )
    assert all(term not in description.lower() for term in removed_terms)


def test_schema_describes_successor_tool_result_and_single_bounce():
    from plugins.gateway_restart.tool import RESTART_SCHEMA

    description = RESTART_SCHEMA["description"]
    assert "Restarted successfully" in description
    assert "Old process:" in description
    assert "New process:" in description
    assert "exactly 'Restarted successfully'" not in description
    # The rewritten tool result is context for the successor, not an
    # outbound message.
    assert "rewrites this tool result" in description
    assert "not a message to send" in description
    assert "do not repeat or quote it" in description
    assert "Continue the interrupted task" in description
    assert "do not call restart again for the same restart" in description.lower()
    assert "ends this turn immediately" not in description.lower()
    # Queued is not completed: the immediate result must say so itself.
    assert "only means the restart was queued" in description
    assert "never completed" in description


def test_queued_result_json_marks_queued_and_names_old_process():
    from plugins.gateway_restart.tool import _result_json

    payload = json.loads(_result_json(
        SimpleNamespace(_draining=True),
        {"status": "chained", "active_agents": 1, "via_service": True},
    ))

    assert payload["success"] is True
    assert payload["queued"] is True
    assert payload["process"] == f"pid {os.getpid()}"
    # The payload must be self-describing: 'process' is the OLD gateway, the
    # successor rewrite — not this reply — is the completion claim.
    assert "not completed" in payload["note"]
    assert "OLD gateway" in payload["note"]
    assert "Restarted successfully" in payload["note"]


def test_socket_result_json_marks_queued_and_names_ack_process():
    from plugins.gateway_restart.tool import _socket_result_json

    payload = json.loads(_socket_result_json(
        {"queued": True, "status": "chained", "pid": 1438,
         "active_agents": 1, "via_service": True}))

    assert payload["queued"] is True
    assert payload["process"] == "pid 1438"
    assert "not completed" in payload["note"]
    assert "OLD gateway" in payload["note"]


def test_plugin_discovery_loads_tool_on_gateway_toolset(_isolate_hermes_home):
    from hermes_cli.plugins import PluginManager
    from tools.registry import registry

    mgr = PluginManager()
    mgr.discover_and_load(force=True)

    loaded = mgr._plugins.get("gateway_restart")
    assert loaded is not None, "gateway_restart plugin was not discovered"
    assert loaded.error is None, f"gateway_restart failed to load: {loaded.error}"
    assert loaded.enabled is True
    assert loaded.manifest.default_enabled is True
    assert loaded.manifest.kind == "backend"
    assert "restart" in loaded.tools_registered

    entry = registry.get_entry("restart")
    assert entry is not None
    assert entry.toolset == "gateway"
    assert callable(entry.check_fn)


# ── check_fn ────────────────────────────────────────────────────────────────


def test_check_fn_true_only_with_live_runner(monkeypatch):
    from plugins.gateway_restart.tool import check_restart_requirements

    monkeypatch.setattr(gateway_run, "_gateway_runner_ref", lambda: None)
    monkeypatch.setattr(
        "gateway.control_socket.identify_gateway", lambda home, **kw: None
    )
    assert check_restart_requirements() is False

    runner, _adapter = make_restart_runner()
    monkeypatch.setattr(gateway_run, "_gateway_runner_ref", lambda: runner)
    assert check_restart_requirements() is True


def test_check_fn_true_when_control_socket_answers(monkeypatch):
    """Worker processes have no runner ref — the socket probe is the answer."""
    from plugins.gateway_restart.tool import check_restart_requirements

    monkeypatch.setattr(gateway_run, "_gateway_runner_ref", lambda: None)
    monkeypatch.setattr(
        "gateway.control_socket.identify_gateway",
        lambda home, timeout=1.0: {"pid": 123},
    )
    assert check_restart_requirements() is True


def test_check_fn_never_raises_on_socket_probe(monkeypatch):
    from plugins.gateway_restart.tool import check_restart_requirements

    monkeypatch.setattr(gateway_run, "_gateway_runner_ref", lambda: None)

    def _boom(home, **kw):
        raise OSError("socket exploded")

    monkeypatch.setattr("gateway.control_socket.identify_gateway", _boom)
    assert check_restart_requirements() is False


# ── handler contract ────────────────────────────────────────────────────────


def test_handler_errors_without_live_runner():
    from plugins.gateway_restart.tool import handle_restart

    result = json.loads(handle_restart({}))
    assert result["success"] is False
    assert result["error"]
    # The typed error describes the real condition: no gateway answered on
    # the control socket (the in-process runner was never the only door).
    assert "control socket" in result["error"].lower()


def test_handler_refuses_cron_sessions(gateway_loop, monkeypatch):
    from plugins.gateway_restart.tool import handle_restart

    runner = _live_runner(monkeypatch, gateway_loop)

    _bind_session(runner, cron_session="1", **_CHAT_SESSION)
    try:
        result = json.loads(handle_restart({}))
    finally:
        clear_session_vars(None)

    assert result["success"] is False
    assert "cron" in result["error"].lower()
    runner.request_restart.assert_not_called()


def test_handler_uses_service_path_under_supervisor(gateway_loop, monkeypatch):
    from plugins.gateway_restart.tool import handle_restart

    runner = _live_runner(monkeypatch, gateway_loop)
    monkeypatch.setenv(EXTERNAL_GATEWAY_SUPERVISOR_ENV, "1")

    _bind_session(runner, **_CHAT_SESSION)
    try:
        result = json.loads(handle_restart({}))
    finally:
        clear_session_vars(None)

    assert result["success"] is True
    assert result["status"] == "restarting"
    assert result["via_service"] is True
    assert "active_agents" in result
    runner.request_restart.assert_called_once_with(
        detached=False, via_service=True, from_update=False
    )


def test_handler_uses_detached_helper_when_unsupervised(gateway_loop, monkeypatch):
    from plugins.gateway_restart.tool import handle_restart

    runner = _live_runner(monkeypatch, gateway_loop)

    _bind_session(runner, **_CHAT_SESSION)
    try:
        result = json.loads(handle_restart({}))
    finally:
        clear_session_vars(None)

    assert result["success"] is True
    assert result["status"] == "restarting"
    assert result["via_service"] is False
    runner.request_restart.assert_called_once_with(
        detached=True, via_service=False, from_update=False
    )


def test_handler_uses_service_path_in_container(gateway_loop, monkeypatch):
    from plugins.gateway_restart.tool import handle_restart

    runner = _live_runner(monkeypatch, gateway_loop)
    monkeypatch.setattr("gateway.restart.is_container_restart_context", lambda: True)

    _bind_session(runner, **_CHAT_SESSION)
    try:
        result = json.loads(handle_restart({}))
    finally:
        clear_session_vars(None)

    assert result["success"] is True
    assert result["via_service"] is True
    runner.request_restart.assert_called_once_with(
        detached=False, via_service=True, from_update=False
    )


def test_handler_reports_committed_restart_without_second_restart(
    gateway_loop, monkeypatch, tmp_path
):
    from plugins.gateway_restart.tool import handle_restart

    runner = _live_runner(monkeypatch, gateway_loop, _restart_requested=True)

    _bind_session(runner, **_CHAT_SESSION)
    try:
        result = json.loads(handle_restart({}))
    finally:
        clear_session_vars(None)

    assert result["success"] is True
    assert result["status"] == "already_in_progress"
    runner.request_restart.assert_not_called()
    # A restart already in flight owns the notify payload — no second write.
    assert not (tmp_path / ".restart_notify.json").exists()


def test_handler_forwards_committed_restart_to_newest_generation(
    gateway_loop, monkeypatch, tmp_path
):
    from plugins.gateway_restart.tool import handle_restart

    runner = _live_runner(
        monkeypatch,
        gateway_loop,
        _restart_requested=True,
        _draining=True,
        _overlap_restart_successor_started=True,
    )
    _install_forwardable_newest(monkeypatch, runner, pid=202)

    _bind_session(runner, **_CHAT_SESSION)
    try:
        result = json.loads(handle_restart({}))
    finally:
        clear_session_vars(None)

    assert result["success"] is True
    assert result["status"] == "forwarded"
    assert result["forwarded_to"] == 202
    assert not (tmp_path / ".restart_notify.json").exists()
    runner.request_restart.assert_not_called()

def test_handler_forwarded_restart_names_newest_generation(
    gateway_loop, monkeypatch, tmp_path
):
    """A forwarded restart is performed by the NEWEST generation, not this
    superseded one: the result's ``process`` must name the forward target."""
    from plugins.gateway_restart.tool import handle_restart

    runner = _live_runner(
        monkeypatch,
        gateway_loop,
        _restart_requested=True,
        _draining=True,
        _overlap_restart_successor_started=True,
    )
    _install_forwardable_newest(monkeypatch, runner, pid=202)

    _bind_session(runner, **_CHAT_SESSION)
    try:
        result = json.loads(handle_restart({}))
    finally:
        clear_session_vars(None)

    assert result["success"] is True
    assert result["status"] == "forwarded"
    assert result["process"] == "pid 202"
    assert "newest" in result["note"]


def test_handler_refuses_generic_shutdown_drain(gateway_loop, monkeypatch):
    from plugins.gateway_restart.tool import handle_restart

    runner = _live_runner(monkeypatch, gateway_loop, _draining=True)
    result = json.loads(handle_restart({}))

    assert result["success"] is False
    assert "shutdown" in result["error"].lower()
    runner.request_restart.assert_not_called()


def test_handler_persists_restart_notify_from_session_context(
    gateway_loop, monkeypatch, tmp_path
):
    from plugins.gateway_restart.tool import handle_restart

    runner = _live_runner(monkeypatch, gateway_loop)

    _bind_session(
        runner,
        platform="discord",
        chat_id="99",
        chat_type="group",
        thread_id="topic-7",
        user_id="u1",
        message_id="m5",
        session_key="tg-99",
    )
    try:
        result = json.loads(handle_restart({}))
    finally:
        clear_session_vars(None)

    assert result["success"] is True

    notify_path = tmp_path / ".restart_notify.json"
    assert notify_path.exists()
    data = json.loads(notify_path.read_text(encoding="utf-8"))
    assert data["platform"] == "discord"
    assert data["chat_id"] == "99"
    assert data["chat_type"] == "group"
    assert data["thread_id"] == "topic-7"
    assert data["message_id"] == "m5"

    # The requester's source is kept for the shutdown-warning routing, same
    # as /restart.
    source = runner._restart_command_source
    assert source is not None
    assert source.chat_id == "99"
    assert source.message_id == "m5"

    # The tool is not a slash-command restart — the redelivery dedup marker stays
    # a /restart-slash-path-only write.
    assert not (tmp_path / ".restart_last_processed.json").exists()


def test_notify_marker_write_is_synchronous_on_the_gateway_loop(
    gateway_loop, monkeypatch
):
    """The queued restart's marker write runs on the gateway loop, not a worker.

    A thread-pool write keeps running after the hand-off future is cancelled
    on timeout, so it can publish ``.restart_notify.json`` for a restart that
    never started — the next gateway boot would read it as a restart that
    succeeded. A write with no await point cannot outlive its hand-off that
    way: it runs inside the coroutine's own step on the gateway loop.
    """
    import gateway.restart as gateway_restart
    from plugins.gateway_restart.tool import handle_restart

    runner = _live_runner(monkeypatch, gateway_loop)
    write_loop: dict = {}

    def _sync_only_write(path, data, **kwargs):
        try:
            write_loop["value"] = asyncio.get_running_loop()
        except RuntimeError:
            # A thread-pool worker has no running loop — the phantom-write
            # failure mode this test pins out.
            write_loop["value"] = None

    monkeypatch.setattr(gateway_restart, "atomic_json_write", _sync_only_write)

    _bind_session(runner, **_CHAT_SESSION)
    try:
        result = json.loads(handle_restart({}))
    finally:
        clear_session_vars(None)

    assert result["success"] is True
    assert write_loop["value"] is gateway_loop


def test_notify_uses_cached_relay_source(gateway_loop, monkeypatch, tmp_path):
    from gateway.config import Platform
    from gateway.session import SessionSource
    from plugins.gateway_restart.tool import handle_restart

    runner = _live_runner(monkeypatch, gateway_loop)
    source = SessionSource(
        platform=Platform.DISCORD,
        chat_id="55",
        chat_type="thread",
        thread_id="999",
        user_id="123456789012345678",
        delivered_via_upstream_relay=True,
    )
    runner._cache_session_source("discord-55", source)
    set_session_vars(
        platform="discord",
        chat_id="55",
        chat_type="thread",
        thread_id="999",
        user_id="123456789012345678",
        session_key="discord-55",
        message_id="m9",
    )
    try:
        result = json.loads(handle_restart({}))
    finally:
        clear_session_vars(None)

    assert result["success"] is True
    notify = json.loads((tmp_path / ".restart_notify.json").read_text())
    assert notify["delivered_via_upstream_relay"] is True
    assert notify["user_id"] == "123456789012345678"
    assert notify["thread_id"] == "999"
    assert notify["message_id"] == "m9"
    assert runner._restart_command_source.delivered_via_upstream_relay is True



# ── control-socket transport (worker processes) ─────────────────────────


def _no_runner(monkeypatch):
    monkeypatch.setattr(gateway_run, "_gateway_runner_ref", lambda: None)


def test_handler_queues_via_control_socket_when_no_runner(monkeypatch):
    """The gateway-chat reality: agent turns run outside the GatewayRunner
    process, so the tool reaches the same restart core through the control
    socket — the transport `hermes gateway restart` already uses."""
    from agent.turn_control import turn_control_field_for
    from hermes_constants import get_hermes_home
    from plugins.gateway_restart.tool import handle_restart

    _no_runner(monkeypatch)
    requested = {}

    def _fake_restart(home, *, restart_hub=False, timeout=15.0):
        requested["home"] = home
        requested["restart_hub"] = restart_hub
        return {
            "queued": True,
            "pid": 3376901,
            "status": "restarting",
            "active_agents": 2,
            "via_service": False,
        }

    monkeypatch.setattr(
        "gateway.control_socket.request_gateway_restart", _fake_restart
    )

    result = json.loads(handle_restart({}))

    assert result["success"] is True
    assert result["status"] == "restarting"
    assert result["active_agents"] == 2
    assert result["via_service"] is False
    # The worker uses the gateway PID from the ACK, never its own process ID.
    assert result["process"] == "pid 3376901"
    assert "draining" not in result
    # Same committed-restart turn-control stamp as the in-process path, so
    # the tool executor ends the turn identically on either transport.
    expected_fields = {
        "success", "status", "process", "active_agents", "via_service",
        "queued", "note", *turn_control_field_for("restarting"),
    }
    assert set(result) == expected_fields
    assert requested["home"] == get_hermes_home()
    assert requested["restart_hub"] is False


def test_handler_socket_request_includes_worker_chat_identity(monkeypatch):
    from plugins.gateway_restart.tool import handle_restart

    _no_runner(monkeypatch)
    requested = {}

    def _fake_restart(home, *, restart_hub=False, timeout=15.0, requester=None):
        requested["requester"] = requester
        requested["restart_hub"] = restart_hub
        return {"queued": True, "status": "restarting"}

    monkeypatch.setattr(
        "gateway.control_socket.request_gateway_restart", _fake_restart
    )
    set_session_vars(
        platform="matrix",
        chat_id="!room:example.org",
        chat_type="group",
        thread_id="thread-7",
        user_id="@user:example.org",
        scope_id="scope-9",
        message_id="$event",
        delivered_via_upstream_relay=True,
    )
    try:
        result = json.loads(handle_restart({}))
    finally:
        clear_session_vars(None)

    assert result["success"] is True
    assert requested["requester"] == {
        "platform": "matrix",
        "chat_id": "!room:example.org",
        "chat_type": "group",
        "thread_id": "thread-7",
        "user_id": "@user:example.org",
        "scope_id": "scope-9",
        "message_id": "$event",
        "delivered_via_upstream_relay": True,
    }


def test_handler_socket_ack_already_in_progress_is_success(monkeypatch):
    from plugins.gateway_restart.tool import handle_restart

    _no_runner(monkeypatch)
    calls = []

    def _fake_restart(home, **kw):
        calls.append(kw)
        return {"queued": False, "status": "already_in_progress", "active_agents": 1}

    monkeypatch.setattr(
        "gateway.control_socket.request_gateway_restart", _fake_restart
    )

    result = json.loads(handle_restart({}))

    assert result["success"] is True
    assert result["status"] == "already_in_progress"
    # One request — the ack itself said no second queue was needed.
    assert len(calls) == 1


def _bind_serving_stamp(serving_pid="1531038", start="19048"):
    """Bind the session's serving-identity stamp exactly as the gateway does
    (contextvars via set_session_vars; caller clears in a finally)."""
    set_session_vars(gateway_pid=serving_pid, gateway_start_time=start)


def _legacy_socket_owner(monkeypatch):
    """A pre-overlap answerer (the live incident: draining predecessor owns
    the socket, reports no overlap state, and acks with its own pid)."""
    monkeypatch.setattr(
        "gateway.control_socket.identify_gateway",
        lambda home, **kw: {"pid": 709505, "start_time": 850305},
    )


def test_handler_socket_refuses_when_owner_is_not_the_serving_process(monkeypatch):
    """Live incident: the turn was served by the overlap successor while the
    control socket was owned by the draining predecessor running pre-overlap
    code. Queueing there chained a restart that could never fire; the tool
    must refuse and name the serving process."""
    from plugins.gateway_restart.tool import handle_restart

    _no_runner(monkeypatch)
    _legacy_socket_owner(monkeypatch)
    requested = []
    monkeypatch.setattr(
        "gateway.control_socket.request_gateway_restart",
        lambda *a, **kw: requested.append(1) or {"queued": True, "pid": 709505})
    _bind_serving_stamp()
    try:
        result = json.loads(handle_restart({}))
    finally:
        clear_session_vars(None)

    assert result["success"] is False
    assert requested == []
    dumped = json.dumps(result)
    assert "1531038" in dumped and "709505" in dumped
    assert "served" in dumped


def test_handler_socket_refuses_unattested_successor_chain(monkeypatch):
    """The answerer attests a successor that is not yet hub-ready: chaining
    onto its drain is still a guess. Refuse until the handoff is proven."""
    from plugins.gateway_restart.tool import handle_restart

    _no_runner(monkeypatch)
    _bind_serving_stamp()
    monkeypatch.setattr(
        "gateway.control_socket.identify_gateway",
        lambda home, **kw: {
            "pid": 709505, "start_time": 850305,
            "overlap": {
                "role": "draining-predecessor",
                "successor_pid": 1531038,
                "successor_start_time": 19048,
                "successor_ready": False,
            },
        },
    )
    requested = []
    monkeypatch.setattr(
        "gateway.control_socket.request_gateway_restart",
        lambda *a, **kw: requested.append(1) or {"queued": True, "pid": 709505})
    try:
        result = json.loads(handle_restart({}))
    finally:
        clear_session_vars(None)

    assert result["success"] is False
    assert requested == []
    assert "1531038" in json.dumps(result)


def test_handler_socket_chained_restart_names_the_serving_process(monkeypatch):
    """A proven handoff (draining predecessor attests THIS serving process as
    its hub-ready successor): the chain is correct, but the result must name
    the process that will actually restart, not the socket owner."""
    from plugins.gateway_restart.tool import handle_restart

    _no_runner(monkeypatch)
    _bind_serving_stamp()
    monkeypatch.setattr(
        "gateway.control_socket.identify_gateway",
        lambda home, **kw: {
            "pid": 709505, "start_time": 850305,
            "overlap": {
                "role": "draining-predecessor",
                "successor_pid": 1531038,
                "successor_start_time": 19048,
                "successor_ready": True,
            },
        },
    )
    monkeypatch.setattr(
        "gateway.control_socket.request_gateway_restart",
        lambda home, **kw: {
            "queued": True, "pid": 709505, "status": "chained",
            "active_agents": 1, "via_service": False,
        })
    try:
        result = json.loads(handle_restart({}))
    finally:
        clear_session_vars(None)

    assert result["success"] is True
    assert result["status"] == "chained"
    assert result["process"] == "pid 1531038"
    assert "709505" in result["note"]

def test_handler_socket_forwarded_restart_names_newest_generation(monkeypatch):
    """Array overlap: the draining answerer forwards the restart to the
    newest generation, and the ack's own ``forwarded_to`` is the proof —
    the result names that generation, never the draining socket owner,
    with no serving stamp needed to see it."""
    from plugins.gateway_restart.tool import handle_restart

    _no_runner(monkeypatch)
    monkeypatch.delenv("HERMES_SESSION_GATEWAY_PID", raising=False)
    monkeypatch.setattr(
        "gateway.control_socket.identify_gateway",
        lambda home, **kw: pytest.fail("identify must not run without a serving stamp"))
    monkeypatch.setattr(
        "gateway.control_socket.request_gateway_restart",
        lambda home, **kw: {
            "queued": True, "pid": 709505, "status": "forwarded",
            "forwarded_to": 1531038, "active_agents": 1, "via_service": False,
        })

    result = json.loads(handle_restart({}))

    assert result["success"] is True
    assert result["status"] == "forwarded"
    assert result["process"] == "pid 1531038"
    assert result["forwarded_to"] == 1531038
    assert "709505" in result["note"]


def _live_registry_rows(monkeypatch, rows):
    """Point the hub's live generation-registry mirror read at fixed rows
    (spawn order — the shape gateway.overlap_registry.read_live_rows
    yields: live fingerprint-verified successor records)."""
    monkeypatch.setattr("gateway.overlap_registry.read_live_rows", lambda *a, **kw: rows)


# The #844 live incident shape: generation 134659 drained into 424242,
# which drained into the newest 557728 — and the conversation is still
# served by the OLDEST one while the NEWEST owns the control socket.
_DRAINING_FORWARD_IDENTIFY = {
    "pid": 557728, "start_time": 910339, "code_sha": "c638cb7f02b",
    "overlap": {"role": "serving"},
}
_DRAINING_FORWARD_ROWS = [
    {"pid": 424242, "start_time": 910211, "predecessor_pid": 134659,
     "state": "attached"},
    {"pid": 557728, "start_time": 910339, "predecessor_pid": 424242,
     "state": "attached"},
]


def test_handler_socket_restart_from_draining_generation_forwards_to_newest(monkeypatch):
    """Live #844 incident: the conversation is served by an OLDER draining
    generation while the NEWEST owns the socket and reports role 'serving'.
    The generation registry proves the array line, so the request proceeds
    against the newest and the result names IT as the process that will
    restart, noting the conversation's own process is superseded."""
    from plugins.gateway_restart.tool import handle_restart

    _no_runner(monkeypatch)
    _live_registry_rows(monkeypatch, _DRAINING_FORWARD_ROWS)
    _bind_serving_stamp(serving_pid="134659")
    monkeypatch.setattr(
        "gateway.control_socket.identify_gateway",
        lambda home, **kw: dict(_DRAINING_FORWARD_IDENTIFY),
    )
    requested = []
    monkeypatch.setattr(
        "gateway.control_socket.request_gateway_restart",
        lambda home, **kw: requested.append(1) or {
            "queued": True, "pid": 557728, "status": "restarting",
            "active_agents": 2, "via_service": False,
        })
    try:
        result = json.loads(handle_restart({}))
    finally:
        clear_session_vars(None)

    assert result["success"] is True
    assert requested == [1], "the proven forward must queue through the newest"
    assert result["process"] == "pid 557728"
    assert "newest" in result["note"]
    assert "134659" in result["note"], "the note must name the draining asker"


def test_handler_socket_forward_refuses_when_requester_not_in_array(monkeypatch):
    """The registry proves nothing about a requester it does not list: an
    unrelated serving pid must never borrow the newest's socket."""
    from plugins.gateway_restart.tool import handle_restart

    _no_runner(monkeypatch)
    _live_registry_rows(monkeypatch, [
        {"pid": 424242, "start_time": 910211, "predecessor_pid": 999001,
         "state": "attached"},
        {"pid": 557728, "start_time": 910339, "predecessor_pid": 424242,
         "state": "attached"},
    ])
    _bind_serving_stamp(serving_pid="134659")
    monkeypatch.setattr(
        "gateway.control_socket.identify_gateway",
        lambda home, **kw: dict(_DRAINING_FORWARD_IDENTIFY),
    )
    requested = []
    monkeypatch.setattr(
        "gateway.control_socket.request_gateway_restart",
        lambda home, **kw: requested.append(1) or {"queued": True, "pid": 557728})
    try:
        result = json.loads(handle_restart({}))
    finally:
        clear_session_vars(None)

    assert result["success"] is False
    assert requested == []
    dumped = json.dumps(result)
    assert "134659" in dumped and "557728" in dumped
    assert "predates overlap reporting" not in dumped


def test_handler_socket_forward_refuses_when_answerer_not_newest(monkeypatch):
    """A serving-role answerer that is NOT the newest registered generation
    (a newer row exists) is not the authoritative forward target."""
    from plugins.gateway_restart.tool import handle_restart

    _no_runner(monkeypatch)
    _live_registry_rows(monkeypatch, [
        {"pid": 557728, "start_time": 910339, "predecessor_pid": 134659,
         "state": "attached"},
        {"pid": 888999, "start_time": 910444, "predecessor_pid": 557728,
         "state": "attached"},
    ])
    _bind_serving_stamp(serving_pid="134659")
    monkeypatch.setattr(
        "gateway.control_socket.identify_gateway",
        lambda home, **kw: dict(_DRAINING_FORWARD_IDENTIFY),
    )
    requested = []
    monkeypatch.setattr(
        "gateway.control_socket.request_gateway_restart",
        lambda home, **kw: requested.append(1) or {"queued": True, "pid": 557728})
    try:
        result = json.loads(handle_restart({}))
    finally:
        clear_session_vars(None)

    assert result["success"] is False
    assert requested == []


def test_socket_owner_action_forward_matrix():
    """The pure decision over registry evidence: only a serving-role
    answerer proven the NEWEST listed generation forwards; junk and empty
    rows tolerate without proving."""
    from plugins.gateway_restart.tool import socket_owner_action

    identify = dict(_DRAINING_FORWARD_IDENTIFY)
    assert socket_owner_action(134659, identify, _DRAINING_FORWARD_ROWS) == "attested-forward"
    # Same array, but the answerer sits mid-array with a newer live row.
    assert socket_owner_action(134659, identify, [
        {"pid": 557728, "predecessor_pid": 134659},
        {"pid": 888999, "predecessor_pid": 557728},
    ]) == "refuse"
    # No registry evidence / junk rows: unprovable keeps refusing.
    assert socket_owner_action(134659, identify, None) == "refuse"
    assert socket_owner_action(134659, identify, []) == "refuse"
    assert socket_owner_action(134659, identify, ["junk", {"pid": 0}, 42]) == "refuse"
    # The requester listed only as a predecessor (the original gateway).
    assert socket_owner_action(134659, identify, [{"pid": 557728, "predecessor_pid": 134659}]) == "attested-forward"
    # Registry proof never overrides the draining-predecessor rules.
    assert socket_owner_action(134659, {
        "pid": 557728, "overlap": {"role": "draining-predecessor"},
    }, _DRAINING_FORWARD_ROWS) == "refuse"


def test_socket_owner_refusal_wording_per_role():
    """The refusal clause must tell the truth about the answerer's role:
    'predates overlap reporting' ONLY for an answerer with no overlap
    block, never for a current-build serving answerer."""
    from plugins.gateway_restart.tool import socket_owner_refusal

    serving = socket_owner_refusal(134659, dict(_DRAINING_FORWARD_IDENTIFY))
    assert "is serving, not draining for a restart" in serving
    assert "predates overlap reporting" not in serving

    successor = socket_owner_refusal(134659, {
        "pid": 557728,
        "overlap": {"role": "overlap-successor", "predecessor_pid": 134659},
    })
    assert "overlap successor" in successor
    assert "predates overlap reporting" not in successor

    unknown = socket_owner_refusal(134659, {
        "pid": 557728, "overlap": {"role": "unknown"},
    })
    assert "could not classify" in unknown
    assert "predates overlap reporting" not in unknown

    # A role the twins do not know still refuses honestly.
    foreign = socket_owner_refusal(134659, {
        "pid": 557728, "overlap": {"role": "banana"},
    })
    assert "could not classify" in foreign

    # Legacy answerer (no overlap block at all) keeps its truthful clause.
    legacy = socket_owner_refusal(134659, {"pid": 709505})
    assert "predates overlap reporting" in legacy


def test_handler_socket_owner_is_the_serving_process_proceeds(monkeypatch):
    """Steady state: the socket owner is the serving process — unchanged
    queue path, identify consulted, ack rendered as before."""
    from plugins.gateway_restart.tool import handle_restart

    _no_runner(monkeypatch)
    _bind_serving_stamp()
    probed = []
    monkeypatch.setattr(
        "gateway.control_socket.identify_gateway",
        lambda home, **kw: probed.append(1) or {"pid": 1531038, "start_time": 19048})
    monkeypatch.setattr(
        "gateway.control_socket.request_gateway_restart",
        lambda home, **kw: {
            "queued": True, "pid": 1531038, "status": "restarting",
            "active_agents": 0, "via_service": False,
        })
    try:
        result = json.loads(handle_restart({}))
    finally:
        clear_session_vars(None)

    assert result["success"] is True
    assert probed == [1]
    assert result["process"] == "pid 1531038"


def test_handler_socket_without_serving_identity_keeps_today_behavior(monkeypatch):
    """A gateway that never stamped the serving identity (pre-fix): no owner
    probe, ack passthrough — refusing there would break every old install."""
    from plugins.gateway_restart.tool import handle_restart

    _no_runner(monkeypatch)
    monkeypatch.delenv("HERMES_SESSION_GATEWAY_PID", raising=False)
    monkeypatch.setattr(
        "gateway.control_socket.identify_gateway",
        lambda home, **kw: pytest.fail("identify must not run without a serving stamp"))
    monkeypatch.setattr(
        "gateway.control_socket.request_gateway_restart",
        lambda home, **kw: {
            "queued": True, "pid": 709505, "status": "chained",
            "active_agents": 0, "via_service": False,
        })

    result = json.loads(handle_restart({}))

    assert result["process"] == "pid 709505"

def test_handler_socket_ack_refusal_surfaces_reason(monkeypatch):
    from plugins.gateway_restart.tool import handle_restart

    _no_runner(monkeypatch)
    monkeypatch.setattr(
        "gateway.control_socket.request_gateway_restart",
        lambda home, **kw: {"queued": False, "reason": "drain already stopping"},
    )

    result = json.loads(handle_restart({}))

    assert result["success"] is False
    assert "drain already stopping" in result["error"]


def test_handler_socket_silence_is_typed_no_gateway_error(monkeypatch):
    from plugins.gateway_restart.tool import handle_restart

    _no_runner(monkeypatch)
    monkeypatch.setattr(
        "gateway.control_socket.request_gateway_restart", lambda home, **kw: None
    )

    result = json.loads(handle_restart({}))

    assert result["success"] is False
    assert "control socket" in result["error"].lower()


def test_handler_cron_refusal_wins_over_socket_transport(monkeypatch):
    """The cron guard fires before any transport — even a healthy socket."""
    from plugins.gateway_restart.tool import handle_restart

    _no_runner(monkeypatch)
    socket_restart = MagicMock(
        return_value={"queued": True, "status": "restarting"}
    )
    monkeypatch.setattr(
        "gateway.control_socket.request_gateway_restart", socket_restart
    )

    set_session_vars(cron_session="1")
    try:
        result = json.loads(handle_restart({}))
    finally:
        clear_session_vars(None)

    assert result["success"] is False
    assert "cron" in result["error"].lower()
    socket_restart.assert_not_called()


# ── loop and runner guards ───────────────────────────────────────────────


def test_handler_survives_runner_without_a_loop(monkeypatch):
    from plugins.gateway_restart.tool import handle_restart

    runner, _adapter = make_restart_runner()  # no _gateway_loop attribute set
    runner.request_restart = MagicMock(return_value=True)
    monkeypatch.setattr(gateway_run, "_gateway_runner_ref", lambda: runner)

    result = json.loads(handle_restart({}))

    assert result["success"] is False
    assert result["error"]
    runner.request_restart.assert_not_called()


def test_handler_refuses_closed_gateway_loop(monkeypatch):
    from plugins.gateway_restart.tool import handle_restart

    loop = asyncio.new_event_loop()
    loop.close()
    runner = _live_runner(monkeypatch, loop)
    result = json.loads(handle_restart({}))

    assert result["success"] is False
    assert "event loop" in result["error"]
    runner.request_restart.assert_not_called()


def test_handler_refuses_unsupported_runner(gateway_loop, monkeypatch):
    from plugins.gateway_restart.tool import handle_restart

    runner = SimpleNamespace(_gateway_loop=gateway_loop, request_restart=MagicMock())
    monkeypatch.setattr(gateway_run, "_gateway_runner_ref", lambda: runner)
    result = json.loads(handle_restart({}))

    assert result["success"] is False
    assert "restart api" in result["error"].lower()
    runner.request_restart.assert_not_called()


def test_handler_refuses_direct_gateway_loop_invocation(gateway_loop, monkeypatch):
    from plugins.gateway_restart.tool import handle_restart

    runner = _live_runner(monkeypatch, gateway_loop)

    async def _call_on_gateway_loop():
        return json.loads(handle_restart({}))

    future = asyncio.run_coroutine_threadsafe(_call_on_gateway_loop(), gateway_loop)
    result = future.result(timeout=5)

    assert result["success"] is False
    assert "worker thread" in result["error"]
    runner.request_restart.assert_not_called()


@pytest.mark.parametrize("failure, named", [
    (None, "TimeoutError: timed out after 2s"),
    (ConnectionResetError(), "ConnectionResetError"),
])
def test_handler_names_failures_with_blank_text(gateway_loop, monkeypatch, failure, named):
    """Live incident: a timed-out forward reported "restart: " and nothing else."""
    from plugins.gateway_restart import tool

    async def _queue(*_args, **_kwargs):
        if failure is None:
            await asyncio.sleep(60)
        raise failure

    runner = _live_runner(monkeypatch, gateway_loop)
    monkeypatch.setattr(tool, "_queue_user_restart", _queue)
    monkeypatch.setattr(tool, "_BEGIN_RESTART_TIMEOUT_S", 2.0)
    result = json.loads(tool.handle_restart({}))

    assert result["success"] is False
    assert named in result["error"]
    runner.request_restart.assert_not_called()



# ── immediate queueing beside other work ────────────────────────────────


def test_other_session_live_queues_the_drain_immediately(gateway_loop, monkeypatch):
    """The drain queues while the other session is still live."""
    from plugins.gateway_restart.tool import handle_restart

    runner = _live_runner(
        monkeypatch,
        gateway_loop,
        _running_agents={"tg-42": object(), "tg-99": object()},
    )
    queued = runner.request_restart

    def _drain_queued(**kwargs):
        # The shared drain owns the wait for the other session: it is queued
        # while that session is still running, not after it clears.
        assert "tg-99" in runner._running_agents
        return queued(**kwargs)

    runner.request_restart = MagicMock(side_effect=_drain_queued)
    slept = MagicMock()
    monkeypatch.setattr(time, "sleep", slept)

    _bind_session(runner, **_CHAT_SESSION)
    try:
        result = json.loads(handle_restart({}))
    finally:
        clear_session_vars(None)

    assert result["success"] is True
    assert result["status"] == "restarting"
    assert result["active_agents"] == 2
    assert result["via_service"] is False
    from agent.turn_control import turn_control_field_for

    expected_fields = {
        "success", "status", "process", "active_agents", "via_service",
        "queued", "note", *turn_control_field_for("restarting"),
    }
    assert set(result) == expected_fields
    assert result["process"] == f"pid {os.getpid()}"
    assert "draining" not in result
    runner.request_restart.assert_called_once()
    # No plugin-side idle poll ran before the drain.
    slept.assert_not_called()


@pytest.mark.parametrize("busy", ["cron", "api"])
def test_extra_cron_or_api_work_queues_drain_immediately(
    gateway_loop, monkeypatch, busy
):
    """The calling session is the only chat agent, but background work runs."""
    from gateway.config import Platform
    from plugins.gateway_restart.tool import handle_restart

    runner = _live_runner(monkeypatch, gateway_loop, _running_agents={"tg-42": object()})

    if busy == "cron":
        monkeypatch.setattr("cron.scheduler.get_running_job_ids", lambda: {"job-7"})
    else:
        api_adapter = SimpleNamespace(active_agent_work_count=lambda: 1)
        runner.adapters = {**runner.adapters, Platform.API_SERVER: api_adapter}

    def _extra_work_count() -> int:
        if busy == "cron":
            return runner._active_cron_job_count()
        return runner._active_api_run_count()

    queued = runner.request_restart

    def _drain_queued(**kwargs):
        # The background work is still running when the drain is queued —
        # the shared drain owns the wait for it, not the tool.
        assert _extra_work_count() > 0
        return queued(**kwargs)

    runner.request_restart = MagicMock(side_effect=_drain_queued)
    slept = MagicMock()
    monkeypatch.setattr(time, "sleep", slept)

    _bind_session(runner, **_CHAT_SESSION)
    try:
        result = json.loads(handle_restart({}))
    finally:
        clear_session_vars(None)

    assert result["success"] is True
    runner.request_restart.assert_called_once()
    # The queue hand-off has no plugin-side idle wait beside it.
    slept.assert_not_called()



# ── a failed begin rolls its provisional state back ─────────────────────────


def test_plugin_to_stop_route_spawns_exactly_one_direct_watcher(
    gateway_loop, monkeypatch
):
    """The watcher probe over the real route: handle_restart →
    _queue_user_restart → request_restart(detached=True) → _run_restart →
    stop(). stop() is the watcher's sole owner — the drain loop launches
    nothing before it — so exactly ONE watcher process spawns even when a
    duplicate stop-side launch fires, and its argv is the direct
    ``gateway.run`` bootstrap, never the legacy CLI."""
    import shutil
    import subprocess

    from plugins.gateway_restart.tool import handle_restart

    runner = _live_runner(monkeypatch, gateway_loop, _running_agents={})
    # The REAL request_restart: this is the production route under test.
    runner.request_restart = gateway_run.GatewayRunner.request_restart.__get__(
        runner, gateway_run.GatewayRunner
    )

    real_launch = runner._launch_detached_restart_watcher
    launches = {"before_stop": 0, "calls": 0}
    order: list[str] = []

    async def _recording_launch():
        launches["calls"] += 1
        if "stop" not in order:
            launches["before_stop"] += 1
        await real_launch()

    runner._launch_detached_restart_watcher = _recording_launch

    stop_completed = threading.Event()

    async def _stop(**_kwargs):
        order.append("stop")
        # The real _stop_impl gate: only a detached restart spawns a watcher,
        # and a duplicate stop into the same teardown must stay idempotent —
        # the latch inside the launcher enforces exactly-one.
        if runner._restart_requested and runner._restart_detached:
            await runner._launch_detached_restart_watcher()
            await runner._launch_detached_restart_watcher()
        # Set only after BOTH awaited launches finished: the main thread
        # synchronizes on this event, never on the "stop" marker that was
        # appended before the awaits (polling it raced the second launch).
        stop_completed.set()

    runner.stop = _stop

    popen_calls = []
    monkeypatch.setattr(gateway_run.os, "getpid", lambda: 321)
    monkeypatch.setattr("shutil.which", lambda _name: None)
    monkeypatch.setattr(
        subprocess, "Popen", lambda cmd, **kw: popen_calls.append(cmd)
    )
    monkeypatch.delenv("HERMES_TEST_ISOLATION", raising=False)

    _bind_session(runner, **_CHAT_SESSION)
    try:
        result = json.loads(handle_restart({}))
    finally:
        clear_session_vars(None)

    assert result["success"] is True
    assert result["status"] == "restarting"

    # The drain runs on the gateway loop after the tool returned; wait for
    # stop() to have COMPLETED — both watcher-launch awaits included — on the
    # event _stop sets at its end (bounded — a hang here is a failure, not a
    # wait). Polling only for the "stop" marker raced the second launch.
    assert stop_completed.wait(timeout=5.0), "the drain never reached stop()"
    assert "stop" in order

    # One watcher contract: nothing launched before stop(), and the duplicate
    # stop-side launch collapsed into the same single spawn.
    assert launches["before_stop"] == 0
    assert launches["calls"] == 2
    assert len(popen_calls) == 1
    argv = popen_calls[0]
    project_root = str(
        Path(gateway_run.__file__).resolve().parent.parent
    )
    assert argv[0] == gateway_run.sys.executable
    assert argv[1] == "-c"
    assert "run_detached_restart_watcher" in argv[2]
    assert argv[-2:] == ["321", project_root]
    # No legacy CLI / service-manager surface anywhere in the spawn.
    joined = " ".join(argv)
    assert "gateway restart" not in joined
    assert "--replace" not in argv
    assert "systemctl" not in joined and "launchctl" not in joined


def test_plugin_to_stop_route_supervised_spawns_no_watcher(
    gateway_loop, monkeypatch
):
    """The same real route under a supervisor: via_service=True keeps the
    exit-75 service-owned path and starts ZERO watchers."""
    import shutil
    import subprocess

    from gateway.restart import EXTERNAL_GATEWAY_SUPERVISOR_ENV
    from plugins.gateway_restart.tool import handle_restart

    monkeypatch.setenv(EXTERNAL_GATEWAY_SUPERVISOR_ENV, "1")

    runner = _live_runner(monkeypatch, gateway_loop, _running_agents={})
    runner.request_restart = gateway_run.GatewayRunner.request_restart.__get__(
        runner, gateway_run.GatewayRunner
    )

    launches = {"n": 0}

    async def _counting_launch():
        launches["n"] += 1
        raise AssertionError("supervised restart must not launch a watcher")

    runner._launch_detached_restart_watcher = _counting_launch

    async def _stop(**_kwargs):
        # Same gate as the unsupervised route test: it reads the REAL flags
        # request_restart set, which must say "service-owned, not detached".
        if runner._restart_requested and runner._restart_detached:
            await runner._launch_detached_restart_watcher()

    runner.stop = _stop

    popen = MagicMock()
    monkeypatch.setattr(subprocess, "Popen", popen)

    _bind_session(runner, **_CHAT_SESSION)
    try:
        result = json.loads(handle_restart({}))
    finally:
        clear_session_vars(None)

    assert result["success"] is True
    assert result["status"] == "restarting"
    assert result["via_service"] is True
    assert runner._restart_via_service is True
    assert runner._restart_detached is False

    # Let the drain run to its stop() on the gateway loop, then verify.
    deadline = time.monotonic() + 5.0
    while runner._restart_task and not runner._restart_task.done():
        if time.monotonic() > deadline:
            break
        time.sleep(0.01)
    assert launches["n"] == 0
    popen.assert_not_called()


# ── the blocked shell paths point at the tool ───────────────────────────────


def test_execute_code_block_message_mentions_restart_tool(monkeypatch):
    import tools.code_execution_tool as cet
    import tools.process_registry as process_registry

    monkeypatch.setattr(cet, "SANDBOX_AVAILABLE", True)
    monkeypatch.setattr(
        process_registry, "_is_supervised_gateway_process", lambda: True
    )

    result = cet.execute_code('import os\nos.system("hermes gateway restart")')

    # Still blocked — the guard is not weakened, only re-pointed.
    assert "Blocked" in result
    assert _RESTART_TOOL_MENTION in result


def test_terminal_block_message_mentions_restart_tool(monkeypatch, tmp_path):
    import tools.terminal_tool as tt
    import tools.process_registry as process_registry

    fake_env = SimpleNamespace(cwd=str(tmp_path))
    monkeypatch.setattr(
        tt,
        "_get_env_config",
        lambda: {
            "env_type": "local",
            "docker_image": "",
            "cwd": str(tmp_path),
            "timeout": 30,
            "local_persistent": False,
        },
    )
    # The lifecycle guard resolves the command cwd through the current seam
    # (tools/terminal_tool_guards.py → _resolve_command_cwd); pin it to the
    # isolated tmp cwd so no host/session cwd record leaks into the scan.
    monkeypatch.setattr(tt, "get_session_cwd", lambda _session_key: None)
    monkeypatch.setattr(tt, "_resolve_command_cwd", lambda **_kw: str(tmp_path))
    monkeypatch.setattr(
        process_registry, "_is_supervised_gateway_process", lambda: True
    )
    tt._active_environments["default"] = fake_env
    tt._last_activity["default"] = time.time()
    try:
        result = tt.terminal_tool(command="systemctl restart hermes-gateway")
    finally:
        tt._active_environments.pop("default", None)
        tt._last_activity.pop("default", None)

    assert "Blocked" in result
    assert _RESTART_TOOL_MENTION in result
    parsed = json.loads(result)
    assert parsed["status"] == "error"


# ── E2E: real imports in a subprocess, real client path ────────────────


_E2E_SCRIPT = r"""
import asyncio, json, sys, threading, tempfile
from pathlib import Path

home = Path(sys.argv[1])
mode = sys.argv[2]

from hermes_constants import get_hermes_home
assert get_hermes_home() == home, (get_hermes_home(), home)

import gateway.run as gateway_run
assert gateway_run._gateway_runner_ref() is None, "subprocess must have no runner"

from plugins.gateway_restart.tool import check_restart_requirements, handle_restart

if mode == "offline":
    # No gateway serving this home: reachability is False and the tool fails
    # with the typed no-gateway error.
    assert check_restart_requirements() is False
    result = json.loads(handle_restart({}))
    assert result["success"] is False, result
    assert "control socket" in result["error"].lower(), result
    print("OFFLINE-OK")
else:
    # A real GatewayControlServer with the restart verb stubbed answers on
    # this home's socket; the tool must queue through the REAL client path.
    from gateway.control_socket import GatewayControlServer

    acks = []

    def _restart_verb(params):
        acks.append(params)
        return {"queued": True, "status": "restarting", "pid": 3376901,
                "active_agents": 3, "via_service": None}

    server = GatewayControlServer(home, verb_handlers={"restart": _restart_verb})
    loop = asyncio.new_event_loop()
    started = threading.Event()

    def _serve():
        asyncio.set_event_loop(loop)
        loop.run_until_complete(_start_and_wait())

    async def _start_and_wait():
        assert await server.start()
        started.set()
        await asyncio.Event().wait()  # serve until stopped

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()
    assert started.wait(timeout=5.0)

    try:
        assert check_restart_requirements() is True
        result = json.loads(handle_restart({}))
        assert result["success"] is True, result
        assert result["status"] == "restarting"
        assert result["active_agents"] == 3
        assert result["process"] == "pid 3376901"
        assert "draining" not in result
        assert acks == [{"restart_hub": False}], acks
        from agent.turn_control import turn_control_field_for
        assert set(result) == {
            "success", "status", "process", "active_agents", "via_service",
            "queued", "note", *turn_control_field_for("restarting"),
        }, sorted(result)
        print("SOCKET-OK")
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=5.0)
        loop.close()
        server.cleanup_files()
"""


@pytest.mark.parametrize("mode", ["offline", "socket"])
def test_control_socket_transport_end_to_end_in_subprocess(
    tmp_path, mode
):
    """Real imports, real control-socket client, no monkeypatching.

    A fresh interpreter with a temp HERMES_HOME reproduces the gateway-chat
    topology (agent turn outside the GatewayRunner process): offline, the
    tool fails honestly; with a live control server answering the restart
    verb, the tool queues through the real client and returns success.
    """
    import os
    import subprocess
    import sys as _sys

    repo_root = str(Path(gateway_run.__file__).resolve().parent.parent)
    env = {
        **{k: v for k, v in os.environ.items() if k.startswith("HERMES_TEST")},
        "HERMES_HOME": str(tmp_path),
        "HOME": str(tmp_path),
        "PATH": os.environ.get("PATH", ""),
        # Keep the subprocess free of any host credentials/flags; cwd (the
        # repo root) is what puts the hermes packages on sys.path.
        "LANG": "C.UTF-8",
        "TZ": "UTC",
    }
    proc = subprocess.run(
        [_sys.executable, "-c", _E2E_SCRIPT, str(tmp_path), mode],
        capture_output=True,
        text=True,
        timeout=60,
        cwd=repo_root,
        env=env,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert ("OFFLINE-OK" if mode == "offline" else "SOCKET-OK") in proc.stdout
