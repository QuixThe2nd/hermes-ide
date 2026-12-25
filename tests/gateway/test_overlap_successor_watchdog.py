"""systemd's watchdog must not kill a healthy overlap successor.

2026-12-25 incident: the predecessor's last accepted ping was 31s old when it
handed MAINPID over, and the successor's first ping came a cadence after its
authority claim. systemd killed the unit 90s after the predecessor's ping.

These tests boot the real ``start_gateway`` against a real notify socket. The
receiver reads the kernel's sender credentials and applies systemd's
``NotifyAccess=main`` rule, so a ping counts only if the main PID sent it.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import struct
import subprocess
import sys
import threading
import time
import uuid
from types import SimpleNamespace

import pytest

import gateway.run as gateway_run
from gateway.config import GatewayConfig
from gateway.overlap_restart import (
    GATEWAY_CLAIM_SUCCESSOR_PENDING, OVERLAP_PREDECESSOR_PID_ENV, OVERLAP_SUCCESSOR_ENV,
    forget_pending_predecessor, handover_systemd_overlap_successor,
)
from gateway.run_shutdown import GatewayShutdownMixin
from gateway.run_startup import GatewayStartupMixin
from gateway.status import get_process_start_time
from gateway.systemd_notify import SystemdWatchdog, notify

pytestmark = pytest.mark.platforms("linux")  # SO_PASSCRED, abstract sockets

INTERVAL = 3.0  # WatchdogSec, the incident's 90s scaled by 30
READY = "READY=1\nSTATUS=Hermes Gateway running"
UNHEALTHY = "STATUS=watchdog unhealthy: event loop progress is late"

# A predecessor's last ping, then its exit after argv[1] seconds.
_PREDECESSOR = """
import os, sys, time
from types import SimpleNamespace
from gateway.overlap_restart import handover_systemd_overlap_successor, resolve_hard_exit_action
from gateway.status import get_process_start_time
from gateway.systemd_notify import notify
runner = SimpleNamespace(
    _overlap_restart_successor_started=True, _overlap_successor_systemd_managed=True,
    _overlap_restart_successor_pid=os.getppid(),
    _overlap_restart_successor_start_time=get_process_start_time(os.getppid()))
notify("WATCHDOG=1")
time.sleep(float(sys.argv[1]))
if sys.argv[2] == "planned":
    assert handover_systemd_overlap_successor(runner, 76)
else:
    assert resolve_hard_exit_action(runner) == "overlap"
"""


class Systemd(threading.Thread):
    """The unit's notify socket and watchdog clock."""

    def __init__(self):
        super().__init__(daemon=True)
        self.address = f"@hermes-watchdog-{uuid.uuid4().hex}"
        self.main_pid = os.getpid()
        self.killed_at = self.last_ping = None
        self.heard: list[tuple[float, int, str]] = []  # every datagram: when, sender, text
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_PASSCRED, 1)
        self._sock.bind("\0" + self.address[1:])
        self._sock.settimeout(0.02)
        self._closing, self._synced = threading.Event(), threading.Event()
        self.start()

    def run(self):
        while not self._closing.is_set():
            try:
                data, control, _flags, _addr = self._sock.recvmsg(4096, 256)
            except socket.timeout:
                data = None
            now = time.monotonic()
            if self.last_ping is not None and now - self.last_ping > INTERVAL:
                self.killed_at = self.killed_at or now
            if data is None:
                continue
            sender = struct.unpack("3i", control[0][2])[0]
            text = data.decode()
            if text == "X_SYNC=1":
                self._synced.set()
                continue
            # Access is decided once, before the datagram's fields apply.
            accepted = sender == self.main_pid
            for field in text.split("\n") if accepted else ():
                if field.startswith("MAINPID="):
                    self.main_pid = int(field.removeprefix("MAINPID="))
                elif field == "WATCHDOG=1":
                    self.last_ping = now
            self.heard.append((now, sender, text))

    def own(self, since: float = 0.0) -> list[str]:
        """What this process has sent since *since*, once the receiver caught up."""
        self._synced.clear()
        assert notify("X_SYNC=1") and self._synced.wait(timeout=10)
        return [text for at, sender, text in list(self.heard)
                if sender == os.getpid() and at >= since]

    def close(self):
        self._closing.set()
        self.join(timeout=5)
        self._sock.close()


@pytest.fixture
def systemd(monkeypatch):
    unit = Systemd()
    monkeypatch.setenv("NOTIFY_SOCKET", unit.address)
    monkeypatch.setenv("WATCHDOG_USEC", str(int(INTERVAL * 1e6)))
    monkeypatch.delenv("WATCHDOG_PID", raising=False)
    monkeypatch.delenv("INVOCATION_ID", raising=False)
    yield unit
    unit.close()
    forget_pending_predecessor()


async def _until(predicate, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "condition not reached"
        await asyncio.sleep(0.02)


def _ping_tasks() -> list[asyncio.Task]:
    return [t for t in asyncio.all_tasks() if t.get_name() == "hermes-systemd-watchdog"]


class _Runner(GatewayStartupMixin, GatewayShutdownMixin):
    """The state ``start_gateway`` touches; the watchdog methods are the real ones."""

    def __init__(self, config, boot_work):
        self.config, self._boot_work = config, boot_work
        self.adapters = {}
        self._running = self._draining = self._restart_requested = False
        self._shutdown_event = asyncio.Event()
        self._systemd_watchdog = self._gateway_health_export_runtime = None
        self.session_store = SimpleNamespace(resolve_session_id_for_key=lambda key: key)
        self.should_exit_cleanly = self.should_exit_with_failure = False
        self.exit_code = self.exit_reason = None

    async def start(self):
        await self._boot_work()
        self._running = True
        return True

    async def wait_for_shutdown(self):
        await self._shutdown_event.wait()
        await self._stop_systemd_watchdog()

    async def _send_restart_notification(self):
        return None

    def _update_runtime_status(self, _gateway_state):
        return None


async def _nothing(*_args):
    return None


@pytest.fixture
def gateway(monkeypatch, tmp_path):
    """Boot the real ``start_gateway``; ``claim.set()`` lets a pending successor claim."""
    monkeypatch.setattr(gateway_run, "_hermes_home", tmp_path)
    monkeypatch.setattr("gateway.status.get_running_pid", lambda: None)
    monkeypatch.setattr("hermes_cli.resource_limits.apply_nofile_soft_limit", lambda: None)
    monkeypatch.setattr("gateway.code_skew.record_boot_fingerprint", lambda: None)
    monkeypatch.setattr("gateway.lifecycle_ledger.record_startup", lambda: None)
    monkeypatch.setattr("gateway.shutdown_flush.recover_pending_to_db", lambda **_kw: 0)
    monkeypatch.setattr("gateway.overlap_restart.start_deferred_adapters", _nothing)
    for name, stub in {
        "_run_planned_stop_watcher": lambda *_a: None,
        "_start_gateway_configure_logging": lambda _verbosity: None,
        "_enable_multiplex_log_routing": lambda _config: None,
        "_start_gateway_start_control_socket": _nothing,
        "_discover_gateway_mcp_tools": _nothing,
        "_start_gateway_start_cron_and_housekeeping":
            lambda *_a, **_kw: (threading.Event(), None, None, None),
        "_start_gateway_shutdown_tail": _nothing,
    }.items():
        monkeypatch.setattr(gateway_run, name, stub)
    claim = threading.Event()
    monkeypatch.setattr(
        gateway_run, "_start_gateway_claim_pid_file",
        lambda *_a, **_kw: True if claim.is_set() else GATEWAY_CLAIM_SUCCESSOR_PENDING)

    def boot(boot_work=_nothing, *, successor=True, watchdog_seconds=90, runner=None):
        monkeypatch.setattr(type(asyncio.get_running_loop()), "add_signal_handler",
                            lambda *_a: None)
        if successor:
            monkeypatch.setenv(OVERLAP_SUCCESSOR_ENV, "1")
            monkeypatch.setenv(OVERLAP_PREDECESSOR_PID_ENV, "4242424")
        config = GatewayConfig(systemd_watchdog_seconds=watchdog_seconds)
        runner = runner or _Runner(config, boot_work)
        monkeypatch.setattr(gateway_run, "GatewayRunner", lambda _config: runner)
        task = asyncio.create_task(gateway_run.start_gateway(config=config, verbosity=None))

        async def shut_down():
            runner._shutdown_event.set()
            await asyncio.wait_for(task, timeout=20)

        return SimpleNamespace(runner=runner, task=task, shut_down=shut_down)

    return SimpleNamespace(boot=boot, claim=claim)


@pytest.mark.parametrize("exit_path", ["planned", "hard"])
@pytest.mark.parametrize("last_ping_age,successor_up_for", [
    (INTERVAL * 31 / 90, INTERVAL * 31 / 90), (INTERVAL * 0.8, INTERVAL * 0.55),
], ids=["incident", "worst_phase"])
@pytest.mark.asyncio
async def test_successor_survives_the_handover(
    systemd, gateway, exit_path, last_ping_age, successor_up_for
):
    """The incident on both exit paths, and the worst phase of both ping timers:
    an old predecessor ping, and a successor whose own ping just went unheard.
    The claim lands 29s after the handover, scaled."""
    predecessor = subprocess.Popen(
        [sys.executable, "-c", _PREDECESSOR, str(last_ping_age), exit_path])
    systemd.main_pid = predecessor.pid
    try:
        await _until(lambda: systemd.last_ping is not None, timeout=60)
        await asyncio.sleep(last_ping_age - successor_up_for)
        gate = gateway.boot()
        await _until(lambda: systemd.main_pid == os.getpid())
        adopted = time.monotonic()
        await asyncio.sleep(INTERVAL * 29 / 90)
        gateway.claim.set()
        await asyncio.sleep(adopted + 1.5 * INTERVAL - time.monotonic())
        assert systemd.killed_at is None, "systemd killed a healthy successor"
        assert predecessor.wait(timeout=20) == 0
        assert systemd.own().count(READY) == 1
        await gate.shut_down()
    finally:
        predecessor.kill()
        predecessor.wait(timeout=20)


@pytest.mark.asyncio
async def test_parked_predecessor_keeps_the_unit_alive(systemd, monkeypatch):
    """While the successor cannot be fingerprinted, the planned exit parks on the
    event loop, so this main PID's ping task cannot run."""
    successor = subprocess.Popen(["sleep", "60"])
    runner = SimpleNamespace(
        _overlap_successor_systemd_managed=True, _overlap_restart_successor_pid=successor.pid,
        _overlap_restart_successor_start_time=get_process_start_time(successor.pid))
    readable_at = time.monotonic() + 1.3 * INTERVAL
    monkeypatch.setattr(
        "gateway.status.get_process_start_time",
        lambda pid: get_process_start_time(pid) if time.monotonic() > readable_at else None)
    watchdog = SystemdWatchdog()
    try:
        assert watchdog.start()
        await _until(lambda: systemd.last_ping is not None)
        assert handover_systemd_overlap_successor(runner, 76)
        await _until(lambda: systemd.main_pid == successor.pid)
        assert systemd.killed_at is None, "systemd killed a parked predecessor"
    finally:
        await watchdog.stop(notify_stopping=False)
        successor.kill()
        successor.wait(timeout=20)


@pytest.mark.asyncio
async def test_forgotten_successor_leaves_the_unit_to_the_newer_generation(
    systemd, tmp_path, monkeypatch
):
    """Only the hub's mirror file still names a live gateway, and systemd's
    socket refuses the first transfers."""
    newer = subprocess.Popen(["sleep", "60"])
    monkeypatch.setattr(
        "plugins.platforms.discord.hub.default_socket_path", lambda: tmp_path / "discord-hub.sock")
    (tmp_path / "hub-overlap-successors.json").write_text(json.dumps([
        {"pid": newer.pid, "start_time": get_process_start_time(newer.pid), "attached": True}]))
    runner = SimpleNamespace(
        _overlap_successor_systemd_managed=True, _overlap_restart_successor_pid=None)
    monkeypatch.setenv("NOTIFY_SOCKET", f"{systemd.address}-refuses")
    accepts = threading.Timer(0.5, os.environ.__setitem__, ("NOTIFY_SOCKET", systemd.address))
    accepts.start()
    try:
        assert handover_systemd_overlap_successor(runner, 76)
        await _until(lambda: systemd.main_pid == newer.pid)
    finally:
        accepts.join()
        newer.kill()
        newer.wait(timeout=20)


@pytest.mark.parametrize("already_claimed", [False, True], ids=["pending", "claimed_at_boot"])
@pytest.mark.asyncio
async def test_slow_boot_is_fed_and_ready_comes_once(systemd, gateway, already_claimed):
    """Adopted at the start of boot work longer than WatchdogSec. The predecessor
    frees the lock when its drain starts, so a successor may own it from boot."""
    if already_claimed:
        gateway.claim.set()
    systemd.main_pid = 0
    before_boot_work = []
    booted = asyncio.Event()

    async def slow_boot():
        before_boot_work.extend(systemd.own())
        systemd.last_ping, systemd.main_pid = time.monotonic(), os.getpid()
        await booted.wait()

    gate = gateway.boot(slow_boot)
    await asyncio.sleep(1.5 * INTERVAL)
    assert systemd.killed_at is None, "systemd killed a booting successor"
    assert before_boot_work == ["WATCHDOG=1"]
    feed = _ping_tasks()
    assert len(feed) == 1
    booted.set()
    if not already_claimed:
        await _until(lambda: gate.runner._running)
        await asyncio.sleep(1.2 * INTERVAL)  # a claim that does not resolve
        assert set(systemd.own()) == {"WATCHDOG=1"}, "pings must not imply readiness"
        gateway.claim.set()
    await _until(lambda: READY in systemd.own())
    gate.runner._start_systemd_watchdog()
    assert _ping_tasks() == feed
    assert systemd.killed_at is None
    await gate.shut_down()
    assert systemd.own().count(READY) == 1
    assert _ping_tasks() == []


@pytest.mark.asyncio
async def test_boot_stall_is_forgiven_but_a_stuck_gateway_goes_quiet(systemd, gateway):
    """A boot step may hold the loop past the lag tolerance. After READY the
    same stall means the gateway stopped serving, and the pings must end."""
    stall = 0.85 * INTERVAL  # cadence plus lag tolerance is 0.75

    async def stalling_boot():
        time.sleep(stall)

    gate = gateway.boot(stalling_boot)
    await _until(lambda: gate.runner._running)
    recovered = time.monotonic()
    await _until(lambda: systemd.own(recovered).count("WATCHDOG=1") >= 2)
    gateway.claim.set()
    await _until(lambda: READY in systemd.own())
    ready = time.monotonic()
    await _until(lambda: "WATCHDOG=1" in systemd.own(ready))
    assert UNHEALTHY not in systemd.own()

    stuck = time.monotonic()
    time.sleep(stall)
    await _until(lambda: UNHEALTHY in systemd.own(stuck))
    await asyncio.sleep(INTERVAL)
    assert "WATCHDOG=1" not in systemd.own(stuck)
    await gate.shut_down()


@pytest.mark.asyncio
async def test_normal_boot_reports_ready_before_its_first_ping(systemd, gateway):
    gateway.claim.set()

    async def boot_work():
        await asyncio.sleep(0.2)
        assert systemd.own() == []

    gate = gateway.boot(boot_work, successor=False)
    await _until(lambda: "WATCHDOG=1" in systemd.own())
    assert systemd.own() == [READY, "WATCHDOG=1"]
    await gate.shut_down()
    assert systemd.own().count("STOPPING=1") == 1


@pytest.mark.parametrize("disabled_by", ["config", "unit"])
@pytest.mark.asyncio
async def test_disabled_watchdog_stays_silent(systemd, gateway, monkeypatch, disabled_by):
    if disabled_by == "unit":
        monkeypatch.delenv("WATCHDOG_USEC")
    gateway.claim.set()
    gate = gateway.boot(watchdog_seconds=0 if disabled_by == "config" else 90)
    await _until(lambda: gate.runner._running)
    await gate.shut_down()
    assert systemd.own() == []
