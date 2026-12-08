"""The overlap successor feeds the unit watchdog from MainPID adoption on.

Regression for the 2026-12-08 watchdog kills: an overlap successor that
systemd had adopted as MainPID stayed silent until ``_on_overlap_authoritative``
started its watchdog — and even then the first ping waited a full cadence —
while the unit's WatchdogSec clock kept running from the predecessor's last
accepted ping, so the adopted successor was SIGKILLed mid-boot (KillMode=mixed
took the whole cgroup, including in-flight turns). Three behaviours are
pinned: the first WATCHDOG=1 goes out at start without awaiting a cadence; a
still-pending successor (authority not yet claimed) already feeds the
watchdog, without reporting readiness it does not have; and the claim-time
start reuses the early feed's ping task instead of growing a second one.
"""

from __future__ import annotations

import asyncio
import threading
import time
from types import SimpleNamespace

import pytest

from gateway.run_shutdown import GatewayShutdownMixin

# No /proc artifacts, PID file or lock record name this pid, so the claim
# loop's authority probe sees a free slot: the claim outcome is decided
# purely by the test's claim gate.
_TEST_PREDECESSOR_PID = 4242424

# 10s watchdog interval -> 5s ping cadence: no steady-state tick can land
# inside a test run, so the sink's exact contents stay deterministic.
_WATCHDOG_USEC = "10000000"


@pytest.fixture
def notify_sink(monkeypatch) -> list:
    """Record every sd_notify datagram instead of sending it."""
    sent: list = []
    monkeypatch.setenv("NOTIFY_SOCKET", "/run/hermes-gateway-test-notify.sock")
    monkeypatch.setenv("WATCHDOG_USEC", _WATCHDOG_USEC)

    def fake_notify(message):
        sent.append(message)
        return True

    monkeypatch.setattr("gateway.systemd_notify.notify", fake_notify)
    return sent


async def _await_predicate(predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.02)
    return False


class _SuccessorRunner(GatewayShutdownMixin):
    """GatewayRunner double carrying exactly the state start_gateway touches.

    The watchdog machinery is deliberately NOT doubled: the mixin (production
    code) provides _start_systemd_watchdog / _stop_systemd_watchdog, so the
    drives below exercise the real lifecycle.
    """

    instances: list = []

    def __init__(self, config):
        self.config = config
        self.adapters = {}
        self._running = False
        self._draining = False
        self._shutdown_event = asyncio.Event()
        self._systemd_watchdog = None
        self._overlap_successor_pending = False
        self._overlap_predecessor_pid = None
        self._launched_as_overlap_successor = False
        self._overlap_restart_successor_started = False
        self._overlap_restart_successor_pid = 0
        self._overlap_deferred_primary_adapters = []
        self._overlap_deferred_secondary_adapters = False
        self._platform_lock_takeover_on_start = False
        self._gateway_health_export_runtime = None
        self.session_store = SimpleNamespace(resolve_session_id_for_key=lambda key: key)
        self.should_exit_cleanly = False
        self.should_exit_with_failure = False
        self.exit_code = None
        self.exit_reason = None
        self._restart_requested = False
        self._restart_via_service = False
        self._control_server = None
        self.restart_notifications = 0
        self.__class__.instances.append(self)

    async def start(self):
        self._running = True
        return True

    async def wait_for_shutdown(self):
        await self._shutdown_event.wait()

    async def _send_restart_notification(self):
        self.restart_notifications += 1


def _boot_pending_overlap_successor(monkeypatch, tmp_path, claim_gate: threading.Event):
    """Patch a real start_gateway drive where the successor claim never
    resolves until *claim_gate* is set. Returns a GatewayConfig factory plus
    the runner class holding the booted instance."""
    import gateway.run as gateway_run
    from gateway.config import GatewayConfig
    from gateway.overlap_restart import (
        GATEWAY_CLAIM_SUCCESSOR_PENDING, OVERLAP_PREDECESSOR_PID_ENV, OVERLAP_SUCCESSOR_ENV,
    )

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(gateway_run, "_hermes_home", tmp_path)
    monkeypatch.setenv(OVERLAP_SUCCESSOR_ENV, "1")
    monkeypatch.setenv(OVERLAP_PREDECESSOR_PID_ENV, str(_TEST_PREDECESSOR_PID))

    monkeypatch.setattr("gateway.status.get_running_pid", lambda: None)
    monkeypatch.setattr("hermes_cli.resource_limits.apply_nofile_soft_limit", lambda: None)
    monkeypatch.setattr("gateway.code_skew.record_boot_fingerprint", lambda: None)
    monkeypatch.setattr("gateway.run._run_planned_stop_watcher", lambda *args: None)
    monkeypatch.setattr("hermes_logging.setup_logging", lambda *args, **kwargs: None)
    monkeypatch.setattr("tools.skills_sync.sync_skills", lambda *args, **kwargs: None)

    async def no_control_socket(_runner):
        return None

    async def no_mcp_discovery(_config):
        return None

    monkeypatch.setattr("gateway.run._start_gateway_start_control_socket", no_control_socket)
    monkeypatch.setattr("gateway.run._discover_gateway_mcp_tools", no_mcp_discovery)
    monkeypatch.setattr(
        "gateway.run._start_gateway_start_cron_and_housekeeping",
        lambda *args, **kwargs: (threading.Event(), None, None, None))

    async def no_deferred_adapters(_runner):
        return None

    monkeypatch.setattr("gateway.overlap_restart.start_deferred_adapters", no_deferred_adapters)

    def fake_claim(*_args, **_kwargs):
        if claim_gate.is_set():
            return True
        return GATEWAY_CLAIM_SUCCESSOR_PENDING

    monkeypatch.setattr("gateway.run._start_gateway_claim_pid_file", fake_claim)

    def capture_signal_handler(_loop, _sig, _handler, *_args):
        return None

    monkeypatch.setattr(type(asyncio.get_running_loop()), "add_signal_handler", capture_signal_handler)

    _SuccessorRunner.instances.clear()
    monkeypatch.setattr("gateway.run.GatewayRunner", _SuccessorRunner)

    def config_factory():
        return GatewayConfig(systemd_watchdog_seconds=90)

    return gateway_run, config_factory


async def _stop_booted_successors() -> None:
    """Let the boot coroutine finish and stop every runner's watchdog."""
    for runner in _SuccessorRunner.instances:
        runner._shutdown_event.set()
    await asyncio.sleep(0)  # release wait_for_shutdown
    for runner in _SuccessorRunner.instances:
        await runner._stop_systemd_watchdog()


@pytest.mark.asyncio
async def test_first_ping_is_sent_immediately_at_start(notify_sink):
    from gateway.systemd_notify import SystemdWatchdog

    watchdog = SystemdWatchdog(config_enabled=True)
    assert watchdog.enabled is True
    assert watchdog.interval_seconds == 10.0

    started = time.monotonic()
    assert watchdog.start() is True
    # Drive the loop: the ping task must fire on its first scheduling, not
    # after one cadence (5s) of silence.
    for _ in range(50):
        await asyncio.sleep(0)

    assert notify_sink == ["WATCHDOG=1"]
    assert time.monotonic() - started < 1.0

    await watchdog.stop(notify_stopping=False)


@pytest.mark.asyncio
@pytest.mark.platforms("posix")
async def test_pending_successor_feeds_the_watchdog_before_the_claim(
        tmp_path, monkeypatch, notify_sink):
    claim_gate = threading.Event()
    gateway_run, gateway_config = _boot_pending_overlap_successor(monkeypatch, tmp_path, claim_gate)

    boot = asyncio.create_task(gateway_run.start_gateway(config=gateway_config(), verbosity=None))
    try:
        # The claim gate never opens: authority is NOT granted during the test,
        # so this ping is the adopted-successor boot feed, not the claim-time one.
        assert await _await_predicate(lambda: "WATCHDOG=1" in notify_sink), (
            "a pending overlap successor (authority claim still unresolved) "
            "must already be feeding the unit watchdog")
        assert notify_sink == ["WATCHDOG=1"], (
            "a pending successor must not report readiness it does not have")
        runner = _SuccessorRunner.instances[0]
        assert runner._overlap_successor_pending is True
        assert runner._systemd_watchdog is not None
    finally:
        await _stop_booted_successors()
        await asyncio.wait_for(boot, timeout=10.0)


@pytest.mark.asyncio
@pytest.mark.platforms("posix")
async def test_claim_time_start_reuses_the_early_feed_and_reports_ready(
        tmp_path, monkeypatch, notify_sink):
    claim_gate = threading.Event()
    gateway_run, gateway_config = _boot_pending_overlap_successor(monkeypatch, tmp_path, claim_gate)

    boot = asyncio.create_task(gateway_run.start_gateway(config=gateway_config(), verbosity=None))
    try:
        assert await _await_predicate(lambda: "WATCHDOG=1" in notify_sink)
        runner = _SuccessorRunner.instances[0]
        early_watchdog = runner._systemd_watchdog
        early_task = early_watchdog.task

        claim_gate.set()  # the lock frees; the claim wins on the next poll

        assert await _await_predicate(lambda: "READY=1" in "".join(notify_sink)), (
            "the authority claim must still report readiness")
        assert runner._overlap_successor_pending is False
        assert runner.restart_notifications == 1
        # One feed, one ping task: the claim-time start must adopt the early
        # feed instead of arming a second ping loop.
        assert runner._systemd_watchdog is early_watchdog
        assert runner._systemd_watchdog.task is early_task
        assert notify_sink == ["WATCHDOG=1", "READY=1\nSTATUS=Hermes Gateway running"]
    finally:
        await _stop_booted_successors()
        await asyncio.wait_for(boot, timeout=10.0)


@pytest.mark.asyncio
async def test_normal_boot_cannot_grow_a_second_ping_task(monkeypatch, notify_sink):
    from gateway.config import GatewayConfig
    from gateway.run import GatewayRunner

    runner = object.__new__(GatewayRunner)
    runner.config = GatewayConfig(systemd_watchdog_seconds=90)
    runner._running = True
    runner._systemd_watchdog = None

    assert runner._start_watchdog_feed() is True
    first_task = runner._systemd_watchdog.task
    assert first_task is not None

    await asyncio.sleep(0)  # let the immediate first ping land
    assert notify_sink == ["WATCHDOG=1"]

    # The normal-boot entry (run.py:11624) reports readiness and a repeat
    # call must reuse the same ping task without a second ping or a second
    # READY.
    assert runner._start_systemd_watchdog() is True
    assert runner._systemd_watchdog.task is first_task
    assert notify_sink == ["WATCHDOG=1", "READY=1\nSTATUS=Hermes Gateway running"]
    assert runner._start_systemd_watchdog() is True
    assert runner._systemd_watchdog.task is first_task
    assert notify_sink == ["WATCHDOG=1", "READY=1\nSTATUS=Hermes Gateway running"]

    await runner._stop_systemd_watchdog()
