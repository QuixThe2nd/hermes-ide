"""What ``gateway_state.json`` says once a restart successor has claimed authority.

Each test boots the real ``start_gateway`` as an overlap successor, holds back the
claim, and then runs the real claim callback against a real status file.
"""

import asyncio
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway import status
from gateway.overlap_restart import release_authority
from tests.gateway.restart_test_helpers import make_restart_runner
from tests.gateway.test_overlap_successor_watchdog import gateway  # noqa: F401 (fixture)

PREDECESSOR_PID = 4242424


def _finish_startup(runner):
    """The last two steps of ``GatewayRunner.start()`` that concern the record."""
    runner._running = True
    runner._update_runtime_status(runner._serving_state())


def _predecessor_releases():
    """The predecessor's drain write, then its real release stamp."""
    status._write_json_file(status._get_runtime_status_path(), {
        **(status.read_runtime_status() or {}), "pid": PREDECESSOR_PID,
        "gateway_state": "draining", "restart_requested": True,
    })
    status.mark_runtime_status_released(os.getpid())
    # The stamp muted the predecessor's process. This one stands for the successor again.
    status._runtime_status_authority_released = False


def _published():
    record = status.read_runtime_status() or {}
    return record.get("gateway_state"), record.get("pid"), record.get("restart_requested")


@pytest.fixture
def successor(gateway, monkeypatch):  # noqa: F811
    """A booted successor: its runner, and ``claim()`` to run the claim callback."""
    monkeypatch.setattr(status, "_runtime_status_authority_released", False)
    claims = asyncio.Queue()

    async def hold_claim(_runner, _predecessor_pid, on_authoritative):
        claims.put_nowait(on_authoritative)

    monkeypatch.setattr("gateway.overlap_restart.claim_authority_when_lock_frees", hold_claim)

    async def boot(*, parked=False):
        runner, _ = make_restart_runner()
        del runner._update_runtime_status  # the helper's mock hides the real method
        runner._startup_parked_platforms = parked
        runner._exit_cleanly = False
        runner.session_store = SimpleNamespace(resolve_session_id_for_key=lambda key: key)
        monkeypatch.setattr(runner, "_send_restart_notification", AsyncMock())

        async def start():
            _finish_startup(runner)
            return True

        monkeypatch.setattr(runner, "start", start)
        gate = gateway.boot(runner=runner, watchdog_seconds=0)
        claim = await asyncio.wait_for(claims.get(), timeout=20)
        return SimpleNamespace(runner=runner, claim=claim, shut_down=gate.shut_down)

    return boot


@pytest.mark.parametrize("parked,state", [(False, "running"), (True, "degraded")])
@pytest.mark.parametrize("last_writer", ["predecessor", "successor"])
@pytest.mark.asyncio
async def test_claim_publishes_the_serving_state(successor, last_writer, parked, state):
    """The predecessor may stamp the record before or after the successor's startup write."""
    if last_writer == "successor":
        _predecessor_releases()
    booted = await successor(parked=parked)
    if last_writer == "predecessor":
        _predecessor_releases()

    await booted.claim()

    assert _published() == (state, os.getpid(), False)
    await booted.shut_down()


def _drain_for_restart(runner):
    runner._restart_requested = runner._draining = True
    runner._update_runtime_status("draining")


def _drain_externally(runner):
    runner._external_drain_active = False
    runner._enter_external_drain()


@pytest.mark.parametrize("drain,restarting", [(_drain_for_restart, True), (_drain_externally, False)])
@pytest.mark.parametrize("last_writer", ["predecessor", "successor"])
@pytest.mark.asyncio
async def test_claim_during_a_drain_reports_the_drain(successor, last_writer, drain, restarting):
    booted = await successor()
    if last_writer == "successor":
        _predecessor_releases()
    drain(booted.runner)
    if last_writer == "predecessor":
        _predecessor_releases()

    await booted.claim()

    assert _published() == ("draining", os.getpid(), restarting)
    await booted.shut_down()


@pytest.mark.parametrize("begun", ["_stop_task", "_shutdown_event"])
@pytest.mark.asyncio
async def test_claim_leaves_a_stopping_gateways_record_alone(successor, begun):
    booted = await successor()
    _predecessor_releases()
    if begun == "_stop_task":
        booted.runner._stop_task = object()
    else:
        booted.runner._shutdown_event.set()
    booted.runner._update_runtime_status("stopped", "stop requested")
    stopped = status.read_runtime_status()

    await booted.claim()

    assert status.read_runtime_status() == stopped
    await booted.shut_down()


@pytest.mark.asyncio
async def test_claim_before_startup_ends_leaves_the_state_to_startup(successor):
    booted = await successor()
    booted.runner._running = False
    _predecessor_releases()

    await booted.claim()
    assert _published()[0] == "handoff"

    _finish_startup(booted.runner)
    assert _published() == ("running", os.getpid(), False)
    await booted.shut_down()


@pytest.mark.asyncio
async def test_a_generation_that_released_the_record_cannot_write_it_again(successor):
    """Not even by winning a late claim after it handed over to its own successor."""
    booted = await successor()
    booted.runner._draining = booted.runner._restart_requested = True
    release_authority(booted.runner)
    released = status.read_runtime_status()

    await booted.claim()
    booted.runner._update_runtime_status("draining")

    assert status.read_runtime_status() == released
    await booted.shut_down()
