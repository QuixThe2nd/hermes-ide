"""A predecessor that is still draining replaces a successor that died."""

import asyncio
import json
import os
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway import overlap_restart
from gateway.restart import GATEWAY_OVERLAP_RESTART_EXIT_CODE, resolve_planned_restart_exit_code


def _runner_and_adapter(spawn_pids):
    adapter = MagicMock()
    adapter.supports_overlap_restart = True
    adapter.spawn_overlap_successor = AsyncMock(side_effect=list(spawn_pids))
    adapter.wait_for_overlap_successor = AsyncMock()
    runner = MagicMock(spec=[])
    runner.adapters = {"discord": adapter}
    runner._profile_adapters = {}
    runner._draining = True
    runner._restart_requested = True
    runner._stop_task = None
    runner._shutdown_event = asyncio.Event()
    runner._overlap_restart_successor_started = False
    runner._overlap_restart_successor_pid = None
    return runner, adapter


@pytest.mark.asyncio
async def test_dead_successor_is_replaced_while_draining(monkeypatch):
    runner, adapter = _runner_and_adapter([100, 200])
    alive = {100: True, 200: True}
    monkeypatch.setattr("gateway.status._pid_exists", lambda pid: alive.get(pid, False))

    assert await overlap_restart.spawn_successor(runner, via_service=True) == 100
    task = asyncio.create_task(overlap_restart.watch_successor(
        runner, via_service=True, poll_seconds=0.01, backoff=(0.01,)))
    await asyncio.sleep(0.05)
    assert adapter.spawn_overlap_successor.await_count == 1

    alive[100] = False  # e.g. the hub restart killed it
    for _ in range(100):
        await asyncio.sleep(0.01)
        if runner._overlap_restart_successor_pid == 200:
            break
    assert runner._overlap_restart_successor_pid == 200
    assert runner._overlap_restart_successor_started is True
    adapter.mark_overlap_successor_lost.assert_called_once()
    assert adapter.mark_overlap_successor_ready.call_count == 2

    runner._stop_task = object()  # stop() began: watcher must exit
    await asyncio.wait_for(task, timeout=1.0)


@pytest.mark.asyncio
async def test_failed_respawn_leaves_legacy_restart_state_and_retries(monkeypatch):
    runner, adapter = _runner_and_adapter([100, RuntimeError("hub down"), None, 300])
    alive = {100: False, 300: True}
    monkeypatch.setattr("gateway.status._pid_exists", lambda pid: alive.get(pid, False))
    await overlap_restart.spawn_successor(runner, via_service=True)

    task = asyncio.create_task(overlap_restart.watch_successor(
        runner, via_service=True, poll_seconds=0.01, backoff=(0.01,)))
    for _ in range(200):
        await asyncio.sleep(0.01)
        if runner._overlap_restart_successor_pid == 300:
            break
    assert runner._overlap_restart_successor_pid == 300
    assert adapter.spawn_overlap_successor.await_count == 4
    runner._draining = False
    await asyncio.wait_for(task, timeout=1.0)


@pytest.mark.asyncio
async def test_lost_successor_clears_started_flag(monkeypatch):
    runner, adapter = _runner_and_adapter([100])
    await overlap_restart.spawn_successor(runner, via_service=True)
    overlap_restart.mark_successor_lost(runner)
    assert runner._overlap_restart_successor_started is False
    assert runner._overlap_restart_successor_pid is None


@pytest.mark.parametrize("exit_path", ["planned", "hard"])
@pytest.mark.asyncio
async def test_unit_goes_to_the_generation_that_replaced_a_lost_successor(monkeypatch, exit_path):
    """Successor 100 restarted into 300 and left while its predecessor, still
    systemd's main PID, was draining."""
    runner, adapter = _runner_and_adapter([100])
    adapter._last_overlap_successor_service_managed = True
    runner._restart_via_service = True
    alive, transfers = {100, 300}, []

    def live_rows(*_args):
        rows = {100: os.getpid(), 300: 100}
        return [{"pid": pid, "predecessor_pid": by} for pid, by in rows.items() if pid in alive]

    monkeypatch.setattr("gateway.status._pid_exists", lambda pid: pid in alive)
    monkeypatch.setattr("gateway.overlap_registry.read_live_rows", live_rows)
    monkeypatch.setattr(overlap_restart, "_generation_snapshot_rows", AsyncMock(side_effect=live_rows))
    monkeypatch.setattr("gateway.systemd_notify.handover_main_pid",
                        lambda pid: transfers.append(pid) or True)

    await overlap_restart.spawn_successor(runner, via_service=True)
    task = asyncio.create_task(overlap_restart.watch_successor(
        runner, via_service=True, poll_seconds=0.01, backoff=(0.01,)))
    alive.discard(100)
    for _ in range(200):
        await asyncio.sleep(0.01)
        if runner._overlap_restart_successor_pid is None:
            break
    runner._stop_task = object()
    await asyncio.wait_for(task, timeout=2.0)
    assert adapter.spawn_overlap_successor.await_count == 1

    code = resolve_planned_restart_exit_code(runner)
    assert code == GATEWAY_OVERLAP_RESTART_EXIT_CODE
    if exit_path == "planned":
        assert overlap_restart.handover_systemd_overlap_successor(runner, code) is True
    else:
        assert overlap_restart.resolve_hard_exit_action(runner) == overlap_restart.HARD_EXIT_OVERLAP
    assert transfers == [300]


@pytest.mark.parametrize("newer_here, expected", [(None, None), (300, 300)], ids=["alone", "beside_ours"])
def test_another_profile_never_counts_as_the_newer_generation(tmp_path, monkeypatch, newer_here, expected):
    """One hub serves every profile, but another profile's gateway runs in another unit."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "ours"))
    monkeypatch.setattr(
        "plugins.platforms.discord.hub.default_socket_path", lambda: tmp_path / "discord-hub.sock")
    monkeypatch.setattr("gateway.overlap_registry.get_process_start_time", lambda _pid: 4242)
    generations = [(newer_here, os.getpid(), "ours"), (400, newer_here or os.getpid(), "theirs")]
    (tmp_path / "hub-overlap-successors.json").write_text(json.dumps([
        {"pid": pid, "start_time": 4242, "predecessor_pid": by, "attached": True,
         "gateway_home": str(tmp_path / home)}
        for pid, by, home in generations if pid]))
    assert overlap_restart.newest_live_other_pid() == expected
