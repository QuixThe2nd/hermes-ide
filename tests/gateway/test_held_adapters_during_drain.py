"""A restart drain must leave held-back adapters alone.

2026-12-24 incident: gateway B held WhatsApp back until its predecessor A
exited, and was draining for its own restart when A did. The watcher connected
WhatsApp through the startup path, which read the drain as "abort startup" and
called ``stop()`` under a running scheduled job.

The watcher, connect path and ``request_restart`` are real. The platform
adapters and ``stop()`` are fakes; a child process stands in for A.
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio

import cron.scheduler as sched
from gateway import overlap_restart
from gateway.config import Platform, PlatformConfig
from hermes_constants import get_hermes_home
from tests.gateway.restart_test_helpers import RestartTestAdapter, make_restart_runner

_PROFILE_CONFIG = "platforms:\n  discord:\n    enabled: true\n    token: reviewer-token\n"
_DOZENS_OF_POLLS = 0.4  # seconds; the watcher polls every 0.01


class _HeldAdapter(RestartTestAdapter):
    """Shared-credential platform; a closed ``gate`` keeps its connect in flight."""

    def __init__(self, platform: Platform, gate: asyncio.Event):
        super().__init__(platform)
        self.gate = gate
        self.live = False
        self.connects = self.disconnects = 0

    async def connect(self, *, is_reconnect: bool = False):
        self.connects += 1
        await self.gate.wait()
        self.live = True
        return True

    async def disconnect(self):
        self.disconnects += 1
        self.live = False


async def _until(predicate) -> None:
    async with asyncio.timeout(10):
        while not predicate():
            await asyncio.sleep(0.01)


class _GatewayB:
    """A serving gateway; ``hold`` keeps one adapter back until predecessor A exits."""

    def __init__(self, monkeypatch, kind: str):
        self.kind = kind
        self.platform = Platform.WHATSAPP if kind == "primary" else Platform.DISCORD
        self.built: list[_HeldAdapter] = []
        self.gate = asyncio.Event()
        self.gate.set()
        self.statuses: dict = {}
        self.jobs: set[str] = set()
        self.predecessor = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
        self.runner = make_restart_runner(platform=Platform.SLACK)[0]
        vars(self.runner).update(
            _overlap_predecessor_pid=self.predecessor.pid, _create_adapter=self._build,
            stop=AsyncMock(), session_store=MagicMock(), pairing_store=MagicMock(),
            pairing_stores={"default": MagicMock(), "reviewer": MagicMock()},
            _failed_platforms={}, _profile_adapters={}, _profile_failed_platforms={},
        )
        monkeypatch.setattr(sched, "_running_job_ids", self.jobs)
        monkeypatch.setattr("gateway.status.write_runtime_status", lambda **fields: (
            self.statuses.update({fields.get("platform"): fields.get("platform_state")})))
        if kind == "secondary":
            reviewer = (home := get_hermes_home()) / "profiles" / "reviewer"
            reviewer.mkdir(parents=True)
            (reviewer / "config.yaml").write_text(_PROFILE_CONFIG, encoding="utf-8")
            monkeypatch.setattr("hermes_cli.profiles.profiles_to_serve",
                                lambda *_a, **_k: [("default", home), ("reviewer", reviewer)])
            monkeypatch.setattr("hermes_cli.profiles.get_active_profile_name", lambda: "default")
            self.runner.config.multiplex_profiles = True

    def _build(self, platform, _config=None) -> _HeldAdapter:
        self.built.append(_HeldAdapter(platform, self.gate))
        return self.built[-1]

    def hold(self) -> None:
        if self.kind == "secondary":
            overlap_restart.defer_secondary_adapter(self.runner, "reviewer", self.platform)
        else:
            overlap_restart.defer_primary_adapter(self.runner, (
                self.platform, PlatformConfig(enabled=True, token="***"), self._build(self.platform)))

    def hold_and_watch(self) -> None:
        self.hold()
        self.watch = asyncio.create_task(
            overlap_restart.watch_deferred_shared_adapters(self.runner, poll_seconds=0.01))

    def predecessor_exits(self) -> None:
        self.predecessor.terminate()
        self.predecessor.wait(timeout=10)

    def begin_restart_under_a_running_job(self) -> None:
        self.jobs.add("nightly")
        assert self.runner.request_restart(via_service=True, overlap=False) is True

    async def begin_restart_mid_connect(self) -> _HeldAdapter:
        self.gate.clear()
        self.hold_and_watch()
        self.predecessor_exits()
        await _until(lambda: self.built and self.built[0].connects)
        self.begin_restart_under_a_running_job()
        return self.built[0]

    def roll_back_drain(self) -> None:
        self.runner._restart_task.cancel()
        self.runner._restart_requested = self.runner._draining = False

    @property
    def published(self) -> _HeldAdapter | None:
        owner = (self.runner.adapters if self.kind == "primary"
                 else self.runner._profile_adapters.get("reviewer", {}))
        return owner.get(self.platform)

    async def assert_only_the_restart_stops(self) -> None:
        """Nothing stops while the job runs; then the restart's own wait does."""
        self.runner.stop.assert_not_awaited()
        self.jobs.clear()
        await asyncio.wait_for(self.runner._restart_task, timeout=10)
        self.runner.stop.assert_awaited_once_with(
            restart=True, detached_restart=False, service_restart=True)


@pytest_asyncio.fixture(params=["primary", "secondary"])
async def gateway(request, monkeypatch):
    for name in ("NOTIFY_SOCKET", "WATCHDOG_USEC", "WATCHDOG_PID"):
        monkeypatch.delenv(name, raising=False)
    made = _GatewayB(monkeypatch, request.param)
    yield made
    made.predecessor_exits()


@pytest.mark.asyncio
async def test_drain_that_began_first_is_not_stopped(gateway):
    """The incident: A exits while B is already draining around a job."""
    gateway.hold_and_watch()
    gateway.begin_restart_under_a_running_job()
    gateway.predecessor_exits()
    await asyncio.sleep(_DOZENS_OF_POLLS)

    assert gateway.published is None
    assert not any(adapter.connects for adapter in gateway.built)
    await gateway.assert_only_the_restart_stops()


@pytest.mark.parametrize("finishes", [False, True], ids=["hangs", "finishes"])
@pytest.mark.asyncio
async def test_drain_mid_connect_tears_the_adapter_down(gateway, finishes):
    """Neither a hung connect nor one that lands in the drain stays registered."""
    first = await gateway.begin_restart_mid_connect()
    if finishes:
        gateway.gate.set()
    await _until(lambda: first.disconnects or gateway.runner.stop.await_count)
    await asyncio.sleep(_DOZENS_OF_POLLS)

    assert not first.live and gateway.published is None
    assert not any(adapter.connects for adapter in gateway.built[1:])
    assert not gateway.runner._failed_platforms and not gateway.runner._profile_failed_platforms
    assert "connecting" not in gateway.statuses.values()
    await gateway.assert_only_the_restart_stops()


@pytest.mark.parametrize("drain", ["never", "before", "mid-connect"])
@pytest.mark.asyncio
async def test_held_adapter_connects_once_no_drain_is_in_the_way(gateway, drain):
    if drain == "mid-connect":
        first = await gateway.begin_restart_mid_connect()
        await _until(lambda: first.disconnects)
        gateway.gate.set()
    else:
        gateway.hold_and_watch()
        if drain == "before":
            gateway.begin_restart_under_a_running_job()
            gateway.predecessor_exits()
    await asyncio.sleep(_DOZENS_OF_POLLS)
    assert gateway.published is None

    gateway.predecessor_exits()
    if drain != "never":
        gateway.roll_back_drain()
    await asyncio.wait_for(gateway.watch, timeout=10)

    assert [adapter for adapter in gateway.built if adapter.live] == [gateway.published]
    assert not gateway.published.disconnects  # a disconnected adapter is never reused
    gateway.runner.stop.assert_not_awaited()


@pytest.mark.parametrize("gateway", ["primary"], indirect=True)
@pytest.mark.asyncio
async def test_claim_during_a_drain_holds_even_the_singleton_listener(gateway):
    """The claim connects port owners at once; a draining claimer must not."""
    gateway.hold()
    gateway.built[0].owns_singleton_listener = True
    gateway.begin_restart_under_a_running_job()

    await overlap_restart.start_deferred_adapters(gateway.runner)

    assert gateway.published is None and not gateway.built[0].connects
    assert gateway.runner._overlap_shared_adapter_watch_task is not None
    await gateway.assert_only_the_restart_stops()


@pytest.mark.parametrize("gateway", ["secondary"], indirect=True)
@pytest.mark.asyncio
async def test_profile_served_during_a_drain_connects_after_rollback(gateway):
    """The profile reconciler records a new profile as served, so nothing else
    would ever retry the adapter this drain kept from connecting."""
    gateway.predecessor_exits()
    gateway.begin_restart_under_a_running_job()
    assert await gateway.runner._start_secondary_profile_adapters() == 0

    gateway.roll_back_drain()
    await _until(lambda: gateway.published and gateway.published.live)


@pytest.mark.parametrize("gateway", ["secondary"], indirect=True)
@pytest.mark.parametrize("draining", [False, True])
@pytest.mark.asyncio
async def test_profile_config_error_only_reaches_the_claim_outside_a_drain(gateway, draining):
    """The claim answers a raise with ``stop()``, which a drain must not get."""
    async def refuse():
        if draining:
            gateway.begin_restart_under_a_running_job()
        raise ValueError("reviewer enables an open policy")

    gateway.hold()
    gateway.predecessor_exits()
    gateway.runner._start_secondary_profile_adapters = refuse
    if not draining:
        with pytest.raises(ValueError, match="open policy"):
            await overlap_restart.start_deferred_adapters(gateway.runner)
        return
    await overlap_restart.start_deferred_adapters(gateway.runner)
    assert gateway.runner._overlap_deferred_secondary_adapters is True
    await gateway.assert_only_the_restart_stops()
