"""A draining overlap predecessor must never sd_notify STOPPING=1.

2026-11-21 incident: the predecessor's stop path stopped the systemd
watchdog at the head of teardown, which emitted ``STOPPING=1`` while the
predecessor was still MAINPID — systemd flipped the still-``active
(running)`` unit to ``deactivating (stop-sigterm)`` with no stop job, and
after the overlap successor took MAINPID the unit STAYED deactivating:
``READY=1`` is ignored in stop states, so the 24h10min TimeoutStopSec
timer kept running against the cgroup the live successor serves in. The
notification must therefore be suppressed whenever the overlap evidence
that picks exit 76 says a successor carries the line; a normal stop keeps
notifying exactly as before. systemd keeps expecting ``WATCHDOG=1`` from a
predecessor that stays silent, so its pings go on until the stop finishes.
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
import time
from typing import Any

import pytest

import cron.scheduler as sched
import gateway.systemd_notify as systemd_notify
from gateway.run_shutdown import GatewayShutdownMixin
from tests.gateway.restart_test_helpers import make_restart_runner


class _StopHeadDouble:
    """Bare double carrying only what the shutdown head reads."""

    def __init__(self, **attrs: Any):
        self._systemd_watchdog = None
        self._restart_requested = False
        self._running = True
        self._draining = False
        self._overlap_restart_successor_started = False
        self._overlap_restart_successor_pid = 0
        self._overlap_restart_successor_start_time = None
        self._overlap_successor_systemd_managed = False
        for key, value in attrs.items():
            setattr(self, key, value)
        self._stop_systemd_watchdog = (
            GatewayShutdownMixin._stop_systemd_watchdog.__get__(self)
        )

    def _clear_plugin_message_injector(self) -> None:
        pass

    async def _cancel_secondary_profile_reconnect_tasks(self) -> None:
        return None

    async def _notify_active_sessions_of_shutdown(self) -> None:
        return None


@pytest.fixture
def notify_sink(monkeypatch) -> list[str]:
    """Capture every sd_notify datagram the gateway would send."""
    sent: list[str] = []
    monkeypatch.setenv("NOTIFY_SOCKET", "/tmp/hermes-test-stopping-notify")
    monkeypatch.setenv("WATCHDOG_USEC", "20000")
    monkeypatch.setattr(
        systemd_notify, "notify", lambda message: sent.append(message) or True
    )
    return sent


async def _armed_watchdog() -> systemd_notify.SystemdWatchdog:
    watchdog = systemd_notify.SystemdWatchdog(lag_tolerance_seconds=1.0)
    assert watchdog.start() is True
    return watchdog


def _assert_ping_task_stopped(
    sink: list[str], watchdog: systemd_notify.SystemdWatchdog
) -> None:
    assert "WATCHDOG=1" in sink  # the task was feeding systemd before the stop
    assert watchdog.task is None  # ... and the stop still ended it


async def _assert_still_pinging(watchdog: systemd_notify.SystemdWatchdog) -> None:
    """systemd was not told about the stop, so it still expects pings."""
    assert watchdog.task is not None and not watchdog.task.done()
    await watchdog.stop(notify_stopping=False)


@pytest.fixture
def live_successor():
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    try:
        yield child
    finally:
        child.terminate()
        child.wait(timeout=10)


def _overlap_attrs(child) -> dict[str, Any]:
    from gateway.status import get_process_start_time

    return dict(
        _overlap_restart_successor_started=True,
        _overlap_restart_successor_pid=child.pid,
        _overlap_restart_successor_start_time=get_process_start_time(child.pid),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("managed", [False, True], ids=["unmanaged", "systemd"])
async def test_stop_sends_no_stopping_beside_a_live_successor(
    notify_sink, live_successor, managed
):
    """The incident shape: STOPPING=1 from the still-MAINPID predecessor
    deactivates the unit under the successor's cgroup, so both stop twins
    must stay silent — the systemd-managed handover state changes nothing."""
    watchdog = await _armed_watchdog()
    await asyncio.sleep(0.04)
    runner = _StopHeadDouble(
        _systemd_watchdog=watchdog,
        _overlap_successor_systemd_managed=managed,
        **_overlap_attrs(live_successor),
    )

    await GatewayShutdownMixin._stop_systemd_watchdog(runner)

    assert "STOPPING=1" not in notify_sink
    await _assert_still_pinging(watchdog)


@pytest.mark.asyncio
async def test_phased_stop_twin_sends_no_stopping_beside_a_live_successor(
    notify_sink, live_successor
):
    """The phased twin (``_stop_begin_teardown``) funnels through the same
    watchdog stop; it must be silent for the same evidence."""
    watchdog = await _armed_watchdog()
    await asyncio.sleep(0.04)
    runner = _StopHeadDouble(_systemd_watchdog=watchdog, **_overlap_attrs(live_successor))

    await GatewayShutdownMixin._stop_begin_teardown(
        runner, GatewayShutdownMixin._StopContext(deferred_count=lambda: 0)
    )

    assert "STOPPING=1" not in notify_sink
    await _assert_still_pinging(watchdog)


@pytest.mark.asyncio
async def test_normal_stop_sends_exactly_one_stopping(notify_sink):
    """No successor carries the line: the ordinary stop notifies systemd
    exactly as before."""
    watchdog = await _armed_watchdog()
    await asyncio.sleep(0.04)
    runner = _StopHeadDouble(_systemd_watchdog=watchdog)

    await GatewayShutdownMixin._stop_systemd_watchdog(runner)

    assert notify_sink.count("STOPPING=1") == 1
    _assert_ping_task_stopped(notify_sink, watchdog)


@pytest.mark.asyncio
async def test_phased_stop_twin_sends_exactly_one_stopping_on_normal_stop(notify_sink):
    watchdog = await _armed_watchdog()
    await asyncio.sleep(0.04)
    runner = _StopHeadDouble(_systemd_watchdog=watchdog)

    await GatewayShutdownMixin._stop_begin_teardown(
        runner, GatewayShutdownMixin._StopContext(deferred_count=lambda: 0)
    )

    assert notify_sink.count("STOPPING=1") == 1
    _assert_ping_task_stopped(notify_sink, watchdog)


def _restarting_gateway(monkeypatch, watchdog, successor=None):
    """A real runner that a scheduled job keeps from finishing its stop."""
    monkeypatch.setattr("gateway.status.remove_pid_file", lambda: None)
    monkeypatch.setattr("gateway.status.write_runtime_status", lambda **_kw: None)
    monkeypatch.setattr(sched, "_running_job_ids", {"nightly"})
    runner, _adapter = make_restart_runner()
    vars(runner).update(_restart_requested=True, _systemd_watchdog=watchdog)
    if successor is not None:
        vars(runner).update(_overlap_attrs(successor), _overlap_successor_systemd_managed=True)
    return runner


both_stop_paths = pytest.mark.parametrize("stop", [
    pytest.param(lambda runner: runner.stop(restart=True, service_restart=True), id="live"),
    pytest.param(GatewayShutdownMixin._stop_impl, id="phased"),
])


@both_stop_paths
@pytest.mark.parametrize("suppressed", [True, False], ids=["suppressed", "permitted"])
@pytest.mark.asyncio
async def test_whole_stop_pings_through_a_job_only_when_suppressed(
    notify_sink, live_successor, monkeypatch, stop, suppressed
):
    """2026-12-24 incident: the pings ended before the wait for a scheduled
    job, so systemd's watchdog killed the unit under that job."""
    watchdog = await _armed_watchdog()
    runner = _restarting_gateway(monkeypatch, watchdog, live_successor if suppressed else None)
    stopping = asyncio.create_task(stop(runner))
    await asyncio.sleep(0.5)
    notify_sink.append("half-way")
    await asyncio.sleep(0.5)

    assert not stopping.done()
    assert ("WATCHDOG=1" in notify_sink[notify_sink.index("half-way"):]) is suppressed
    sched._running_job_ids.clear()
    await asyncio.wait_for(stopping, timeout=30)
    assert watchdog.task is None
    assert notify_sink.count("STOPPING=1") == (0 if suppressed else 1)


@both_stop_paths
@pytest.mark.asyncio
async def test_suppressed_stop_that_fails_leaves_no_ping_task(
    notify_sink, live_successor, monkeypatch, stop
):
    """A leaked task would vouch for a gateway that no longer serves."""
    watchdog = await _armed_watchdog()
    runner = _restarting_gateway(monkeypatch, watchdog, live_successor)

    async def broken_drain(*_args):
        assert watchdog.task is not None  # still pinging when the wait begins
        raise RuntimeError("drain broke")

    runner._drain_active_agents = broken_drain
    with pytest.raises(RuntimeError, match="drain broke"):
        await stop(runner)

    assert watchdog.task is None


@pytest.mark.asyncio
async def test_stuck_loop_goes_quiet_during_a_suppressed_stop(
    notify_sink, live_successor, monkeypatch
):
    """Pinging through the stop must not hide a loop that stopped turning."""
    watchdog = await _armed_watchdog()
    runner = _restarting_gateway(monkeypatch, watchdog, live_successor)

    async def wedge_the_loop():
        time.sleep(1.5)  # past the watchdog's one-second lag tolerance
        notify_sink.append("wedged")
        sched._running_job_ids.clear()

    runner._notify_active_sessions_of_shutdown = wedge_the_loop
    await asyncio.wait_for(runner.stop(restart=True, service_restart=True), timeout=30)

    after = notify_sink[notify_sink.index("wedged"):]
    assert "STATUS=watchdog unhealthy: event loop progress is late" in after
    assert not {"WATCHDOG=1", "STOPPING=1"} & set(after)


def test_dead_successor_keeps_notifying():
    """A provably dead successor is a serial replacement: the stop path
    notifies systemd exactly as a normal stop would."""
    from gateway.overlap_restart import stopping_notify_permitted

    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait(timeout=10)
    runner = _StopHeadDouble(**_overlap_attrs(child))

    assert stopping_notify_permitted(runner) is True


def test_unfingerprintable_successor_stays_silent(live_successor):
    """A successor we cannot fingerprint is never guessed about: silence
    cannot order the unit torn down, STOPPING=1 can."""
    from gateway.overlap_restart import stopping_notify_permitted

    runner = _StopHeadDouble(
        **dict(
            _overlap_attrs(live_successor),
            _overlap_restart_successor_start_time=None,
        )
    )

    assert stopping_notify_permitted(runner) is False
