"""A successor must end up with the adapters its predecessors were holding.

2026-12-26 incident: a new gateway connected WhatsApp while an older one still
held the session, failed on the session lock, and parked WhatsApp for good.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading

import pytest

import gateway.run as gateway_run
from gateway import overlap_restart, status
from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.overlap_restart import (
    OVERLAP_PREDECESSOR_PID_ENV, OVERLAP_SUCCESSOR_ENV, forget_pending_predecessor, overlap_attachment,
)
from hermes_constants import get_hermes_home
from tests.gateway.restart_test_helpers import RestartTestAdapter
from tests.gateway.test_held_adapters_during_drain import _HeldAdapter, gateway  # noqa: F401 - fixture
from tests.gateway.test_overlap_successor_watchdog import _until

_LOCK = ("whatsapp-session", "/session")


class _LockedAdapter(_HeldAdapter):
    """Connects as WhatsApp does: the session lock decides."""

    async def connect(self, *, is_reconnect: bool = False):
        self.connects += 1
        self.live = self._acquire_platform_lock(*_LOCK, "WhatsApp session")
        return self.live

    async def disconnect(self):
        self._release_platform_lock()
        await super().disconnect()


@pytest.fixture
def lock_holder(monkeypatch, tmp_path):
    """A live gateway outside the successor's registry that holds the session lock."""
    monkeypatch.setenv("HERMES_GATEWAY_LOCK_DIR", str(tmp_path / "locks"))
    holder = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)", "hermes-gateway"])
    status._write_json_file(status._get_scope_lock_path(*_LOCK), {
        "pid": holder.pid, "start_time": status.get_process_start_time(holder.pid)})
    yield holder
    holder.kill()
    holder.wait(timeout=20)


@pytest.mark.spawns_gateway_lookalike
@pytest.mark.asyncio
async def test_lock_conflict_after_a_handover_is_retried(gateway, lock_holder, monkeypatch):  # noqa: F811
    runner, platform = gateway.runner, gateway.platform

    def build(platform, _config=None):
        gateway.built.append(_LockedAdapter(platform, gateway.gate))
        return gateway.built[-1]

    gateway._build = runner._create_adapter = build
    runner._launched_as_overlap_successor = True
    monkeypatch.setattr("gateway.run._reconnect_backoff", lambda _attempt: 0.05)
    monkeypatch.setattr("hermes_cli.profiles.get_profile_dir", lambda name: get_hermes_home() / "profiles" / name)
    gateway.hold_and_watch()
    gateway.predecessor_exits()
    await _until(lambda: runner._failed_platforms or runner._profile_failed_platforms)
    assert gateway.published is None

    lock_holder.kill()
    lock_holder.wait(timeout=20)
    if gateway.kind == "primary":
        await runner._reconnect_failed_platform(platform, runner._failed_platforms[platform]["next_retry"])
    await _until(lambda: gateway.published is not None)
    assert gateway.published.live


@pytest.mark.parametrize("older", [False, True], ids=["predecessor", "predecessor_and_an_older_gateway"])
@pytest.mark.asyncio
async def test_successor_that_owns_the_lock_from_boot_waits_for_its_predecessor(monkeypatch, tmp_path, older):
    """A predecessor frees the gateway lock when its drain starts, which may be
    before its successor boots, and holds its platforms until it exits. No hub
    here has a record of the older gateway: only the spawner named it."""
    monkeypatch.delenv("NOTIFY_SOCKET", raising=False)
    monkeypatch.setattr(gateway_run, "_hermes_home", get_hermes_home())
    monkeypatch.setattr(gateway_run, "_start_gateway_configure_logging", lambda _verbosity: None)
    runners, attachments = [], []

    def start_cron(runner):
        runners.append(runner)  # the boot is over, and this process owns the gateway lock
        return threading.Event(), None, None, None

    monkeypatch.setattr(gateway_run, "_start_gateway_start_cron_and_housekeeping", start_cron)

    class _HubAdapter(RestartTestAdapter):
        supports_overlap_restart = True

        async def connect(self, *, is_reconnect: bool = False):
            attachments.append(overlap_attachment())
            return True

    free = asyncio.Event()
    free.set()
    whatsapp = _HeldAdapter(Platform.WHATSAPP, free)
    built = {Platform.DISCORD: _HubAdapter(), Platform.WHATSAPP: whatsapp}
    config = GatewayConfig(
        platforms={platform: PlatformConfig(enabled=True, token="***") for platform in built},
        sessions_dir=tmp_path / "sessions")
    monkeypatch.setattr(
        gateway_run.GatewayRunner, "_create_adapter", lambda _self, platform, _config: built[platform])

    looks, answer = [], overlap_restart.generation_array_for_runner
    monkeypatch.setattr(overlap_restart, "generation_array_for_runner",
                        lambda runner: looks.append(runner) or answer(runner))
    predecessor, oldest = (
        subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"]) for _ in range(2))
    monkeypatch.setenv(OVERLAP_SUCCESSOR_ENV, "1")
    monkeypatch.setenv(OVERLAP_PREDECESSOR_PID_ENV, str(predecessor.pid))
    if older:
        monkeypatch.setenv("HERMES_OVERLAP_ANCESTORS", json.dumps(
            [[process.pid, status.get_process_start_time(process.pid)] for process in (predecessor, oldest)]))
    boot = asyncio.create_task(gateway_run.start_gateway(config=config, verbosity=None))
    try:
        await _until(lambda: runners or boot.done(), timeout=120)
        assert not runners[0]._overlap_successor_pending
        assert whatsapp.connects == 0, "connected beside the predecessor"
        assert attachments[0].get("overlap_predecessor_pid") == predecessor.pid

        predecessor.kill()
        predecessor.wait(timeout=20)
        if older:
            seen = len(looks)
            await _until(lambda: len(looks) > seen + 2 or whatsapp.connects, timeout=60)
            assert whatsapp.connects == 0, "connected beside the oldest gateway"
            assert "HERMES_OVERLAP_ANCESTORS" not in os.environ, "tool children would inherit it"
            oldest.kill()
            oldest.wait(timeout=20)
        await _until(lambda: Platform.WHATSAPP in runners[0].adapters, timeout=60)
        assert whatsapp.live
    finally:
        for process in (predecessor, oldest):
            process.kill()
            process.wait(timeout=20)
        for runner in runners:
            await runner.stop()
        await asyncio.wait_for(boot, timeout=60)
        forget_pending_predecessor()
        status.release_gateway_runtime_lock()
        status.remove_pid_file()
