"""``/bg`` and live background delegations inside the restart accounting.

``_background_tasks`` used to be invisible to ``_active_work_count()``, and
cancelling the /bg coroutine only cancelled the asyncio view of its executor
work — the worker thread kept running while every count read zero. These
regressions pin all three sides: a pending /bg blocks the count, a cancelled
/bg with a live worker stays counted through the deferred-worker registry,
and the worker's delayed completion is what finally unblocks it.

The second half covers background DELEGATIONS: owned work and undelivered
results hold the restart, for a bounded time; external records never do.
"""

import asyncio
import concurrent.futures
import os
import threading
import time
from collections import OrderedDict
from unittest.mock import AsyncMock, MagicMock

import pytest

import gateway.run as gateway_run
from gateway.platforms.event import MessageEvent
from tests.gateway.restart_test_helpers import make_restart_runner, make_restart_source
from tools import async_delegation as ad
from tools import async_delegation_restart as adr
from tools.process_registry import process_registry


def _pending_future(*, watcher: bool = False) -> concurrent.futures.Future:
    future = concurrent.futures.Future()
    if watcher:
        future._hermes_supervised_watcher = True  # type: ignore[attr-defined]
    return future


# ── pending /bg tasks are counted work ──────────────────────────────────────


def test_pending_background_task_blocks_the_active_work_count():
    runner, _adapter = make_restart_runner()
    assert runner._active_work_count() == 0

    runner._background_tasks.add(_pending_future())
    # The tolerant count first: this is the regression that bit — a pending
    # /bg task read as zero active work.
    assert runner._active_work_count() == 1
    assert runner._authoritative_active_work_count() == 1

    # A second pending task is a second unit, and a completed one is none.
    done = concurrent.futures.Future()
    done.set_result(None)
    runner._background_tasks.add(done)
    runner._background_tasks.add(_pending_future())
    assert runner._active_work_count() == 2


def test_supervised_watchers_are_not_counted_as_restart_work():
    """Permanent supervised watchers share ``_background_tasks`` with /bg —
    counting them would wedge every restart at "1 active unit" forever
    (the same exclusion ``_scale_to_zero_has_live_background_work`` uses)."""
    runner, _adapter = make_restart_runner()
    runner._background_tasks.add(_pending_future(watcher=True))
    runner._background_tasks.add(_pending_future(watcher=True))
    assert runner._pending_background_task_count() == 0
    assert runner._authoritative_active_work_count() == 0

    # Transient work beside the watchers still counts.
    runner._background_tasks.add(_pending_future())
    assert runner._pending_background_task_count() == 1


@pytest.mark.asyncio
async def test_secondary_reconnect_does_not_pin_draining_predecessor(monkeypatch):
    """A permanent profile reconnect is service maintenance, not active work.

    The predecessor must still wait for a real turn, but completing that turn
    must release the drain even while the reconnect keeps retrying.
    """
    runner, adapter = make_restart_runner()
    runner._profile_failed_platforms = {}
    reconnect_started = asyncio.Event()
    drain_wait_started = asyncio.Event()
    real_wait = runner._await_active_work_before_restart

    async def observed_wait():
        drain_wait_started.set()
        return await real_wait()

    async def reconnect(_profile_name, _platform):
        reconnect_started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(runner, "_run_secondary_profile_reconnect", reconnect)
    monkeypatch.setattr(runner, "_await_active_work_before_restart", observed_wait)
    runner._running_agents["agent:main:discord:dm:1"] = MagicMock()
    assert runner._restart_wait_blocking_count() == 1
    runner._schedule_secondary_profile_reconnect("secondary", adapter.platform, adapter)
    reconnect_task = runner._profile_failed_platforms["secondary"][adapter.platform]
    runner.stop = AsyncMock()
    runner._launch_detached_restart_watcher = AsyncMock()

    try:
        await asyncio.wait_for(reconnect_started.wait(), timeout=2)
        assert runner.request_restart(detached=False, via_service=True) is True
        await asyncio.wait_for(drain_wait_started.wait(), timeout=2)
        runner.stop.assert_not_awaited()

        runner._running_agents.clear()
        assert runner._restart_wait_blocking_count() == 0
        await asyncio.wait_for(runner._restart_task, timeout=2)
        runner.stop.assert_awaited_once_with(
            restart=True, detached_restart=False, service_restart=True
        )
        assert not reconnect_task.done()
    finally:
        tasks = [reconnect_task, getattr(runner, "_restart_task", None)]
        for task in tasks:
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(*(task for task in tasks if task is not None), return_exceptions=True)


# ── cancelling the coroutine must not lose the running worker ───────────────


class _SingleShotExecutor:
    """Executor double whose worker is already running when submitted."""

    def __init__(self, future: concurrent.futures.Future):
        self._future = future
        self.submitted = []

    def submit(self, fn, /, *args, **kwargs):
        self.submitted.append((fn, args, kwargs))
        return self._future


@pytest.mark.asyncio
async def test_cancelled_bg_keeps_its_live_executor_worker_counted():
    """The restart cancels the /bg coroutine; the worker thread never sees
    that cancellation. The still-running future must move into the
    deferred-worker registry so the drain keeps waiting for it."""
    runner, _adapter = make_restart_runner()
    worker = concurrent.futures.Future()
    assert worker.set_running_or_notify_cancel() is True  # cannot be cancelled now
    runner._get_executor = lambda: _SingleShotExecutor(worker)
    agent = MagicMock(name="bg-agent")
    agent_holder: dict = {"agent": agent}

    async def run_sync():  # pragma: no cover — the fake worker never runs it
        return {"final_response": ""}

    task = asyncio.create_task(
        runner._run_background_agent_executor_work(run_sync, agent_holder)
    )
    for _ in range(10):
        await asyncio.sleep(0)  # let the submit + wrap_future settle

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # The worker survived the coroutine's cancellation and stays counted:
    # it is registered with its agent (so the interrupt hook can reach it)
    # and every accounting path still sees one unit of work.
    assert runner._deferred_agent_workers[worker] is agent
    assert worker.done() is False
    assert runner._active_deferred_agent_worker_count() == 1
    assert runner._pending_background_task_count() == 0  # coroutine is gone
    assert runner._authoritative_active_work_count() == 1


@pytest.mark.asyncio
async def test_delayed_worker_completion_finally_unblocks_the_count():
    """Continuation of the cancelled case: when the worker thread does finish,
    the registry entry drains and the count returns to zero — the block is
    bounded by the worker's real completion, never by a timeout."""
    runner, _adapter = make_restart_runner()
    worker = concurrent.futures.Future()
    assert worker.set_running_or_notify_cancel() is True
    runner._get_executor = lambda: _SingleShotExecutor(worker)
    agent_holder: dict = {"agent": MagicMock()}

    task = asyncio.create_task(
        runner._run_background_agent_executor_work(lambda: None, agent_holder)
    )
    for _ in range(10):
        await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert runner._active_deferred_agent_worker_count() == 1

    worker.set_result({"final_response": "late but finished"})
    for _ in range(10):
        await asyncio.sleep(0)  # let the done callbacks run

    assert worker.done() is True
    assert worker not in runner._deferred_agent_workers
    assert runner._active_deferred_agent_worker_count() == 0
    assert runner._authoritative_active_work_count() == 0

# ── live background delegations are counted restart work ────────────────────


@pytest.fixture()
def _delegation_state():
    """Clean async-delegation registry + completion queue around one test."""
    ad._reset_for_tests()
    _drain_completion_queue()
    yield
    # Let just-released workers finalize BEFORE resetting, so their events
    # land in this test's queue instead of leaking into the next one.
    deadline = time.monotonic() + 2.0
    while ad.active_count() and time.monotonic() < deadline:
        time.sleep(0.02)
    ad._reset_for_tests()
    _drain_completion_queue()


def _drain_completion_queue() -> None:
    while not process_registry.completion_queue.empty():
        process_registry.completion_queue.get_nowait()


def _wait_until_finalized(delegation_id: str) -> None:
    deadline = time.monotonic() + 5.0
    while ad._records[delegation_id]["status"] in ad._LIVE_STATES:
        assert time.monotonic() < deadline, "the record never finalized"
        time.sleep(0.01)


def _drain_event_for(delegation_id: str):
    """Pop events as the watcher does until this one is mid-delivery and its runner is gone."""
    while (evt := process_registry.completion_queue.get(timeout=5)).get("delegation_id") != delegation_id:
        pass
    _wait_until_finalized(delegation_id)
    return evt


def _dispatch_controlled(delegation_id: str, *, interrupt_fn=None) -> threading.Event:
    """Dispatch an OWNED running delegation parked until the returned Event."""
    started, release = threading.Event(), threading.Event()

    def _runner():
        started.set()
        release.wait(timeout=30)
        return {"status": "completed", "summary": "done"}

    ad.dispatch_async_delegation(
        delegation_id=delegation_id, goal="hold the restart open", context=None, toolsets=None, role="leaf",
        model=None, session_key="agent:main:discord:dm:4242", runner=_runner, interrupt_fn=interrupt_fn)
    assert started.wait(timeout=5), "delegation worker never started"
    return release


def test_owned_running_delegation_blocks_then_releases(_delegation_state):
    """A running child counts as work, and so does its finished result until it is delivered."""
    runner, _adapter = make_restart_runner()
    release = _dispatch_controlled("deleg_owned_run")
    assert (runner._active_work_count(), runner._authoritative_active_work_count()) == (1, 1)
    release.set()
    _drain_event_for("deleg_owned_run")
    assert (runner._active_work_count(), runner._authoritative_active_work_count()) == (1, 1)
    assert ad.claim_completion_delivery("deleg_owned_run", "claim")
    assert ad.complete_completion_delivery("deleg_owned_run", "claim")
    assert (runner._active_work_count(), runner._authoritative_active_work_count()) == (0, 0)


def test_finalizing_delegation_blocks_for_a_bounded_time(_delegation_state, monkeypatch):
    """A record inside ``_finalize`` still owns a runner and blocks. One whose write failed
    stays there forever, so the restart stops waiting for it at the bound."""
    runner, _adapter = make_restart_runner()
    entered, proceed, push = threading.Event(), threading.Event(), ad._push_completion_event

    def parked_push(*args):
        entered.set()
        proceed.wait(timeout=30)
        push(*args)

    monkeypatch.setattr(ad, "_push_completion_event", parked_push)
    _dispatch_controlled("deleg_finalizing").set()
    try:
        assert entered.wait(timeout=5), "worker never reached _finalize"
        assert runner._authoritative_active_work_count() == 1
        monkeypatch.setattr(adr, "_hold_clock", lambda: time.monotonic() + adr._COMPLETION_HOLD_MAX_SECONDS)
        assert runner._authoritative_active_work_count() == 0
    finally:
        proceed.set()
    _drain_event_for("deleg_finalizing")


@pytest.mark.parametrize("register", ["register_background_delegation", "register_inline_wait"])
def test_external_record_never_blocks(_delegation_state, register):
    """A mission or a foreground wait has no runner here: counting it could park a restart on a person."""
    runner, _adapter = make_restart_runner()
    getattr(ad, register)(delegation_id="deleg_external", session_key="agent:main:discord:dm:9")
    assert ad.active_count() == 1  # capacity/scale-to-zero still see it
    assert (runner._active_work_count(), runner._authoritative_active_work_count()) == (0, 0)
    ad._reset_for_tests()


@pytest.mark.asyncio
async def test_delegation_probe_failure_keeps_the_drain_blocked_then_heals(_delegation_state, monkeypatch):
    """An unreadable registry is work that cannot be proven absent: it holds the whole restart,
    which proceeds once the probe answers zero again. Only the tolerant count reads it as zero."""
    monkeypatch.setattr(gateway_run, "_RESTART_WAIT_RETRY_SLEEP_S", 0.01)
    runner, _adapter = make_restart_runner()
    runner.stop = AsyncMock()
    monkeypatch.setattr(adr, "owned_active_count", MagicMock(side_effect=RuntimeError("registry unreadable")))
    assert (runner._active_work_count(), runner._probed_active_work_count()) == (0, None)
    with pytest.raises(RuntimeError, match="registry unreadable"):
        runner._authoritative_active_work_count()

    assert runner.request_restart() is True
    await asyncio.sleep(0.3)  # many drain iterations under the failed probe
    runner.stop.assert_not_called()
    assert runner._draining is True
    monkeypatch.setattr(adr, "owned_active_count", lambda: 0)
    await asyncio.wait_for(runner._restart_task, timeout=5)
    runner.stop.assert_awaited_once_with(restart=True, detached_restart=False, service_restart=False)


def _delivering_runner(monkeypatch):
    """A restart runner that can claim and settle completions like a real one."""
    monkeypatch.setattr(gateway_run, "_RESTART_WAIT_RETRY_SLEEP_S", 0.01)
    runner, adapter = make_restart_runner()
    runner._completion_delivery_lock = threading.Lock()
    runner._completion_deliveries_inflight = set()
    runner._completion_deliveries_delivered = OrderedDict()
    runner._completion_delivery_retention = 16
    return runner, adapter


@pytest.mark.asyncio
@pytest.mark.parametrize("case", [
    "slow_hook", "batched", "queued", "refused", "session_cap", "starting_at_stop", "queued_at_stop"])
async def test_accepted_result_settles_with_its_turn(_delegation_state, monkeypatch, case):
    """Acceptance only schedules the turn. The restart waits until it starts, and a
    result whose turn never starts is left pending for the next boot."""
    runner, adapter = _delivering_runner(monkeypatch)
    ids = ["deleg_a", "deleg_b"] if case == "batched" else ["deleg_a"]
    refusals = ("refused", "session_cap")
    starts = case not in refusals and not case.endswith("at_stop")
    gate, turns, stopped = asyncio.Event(), [], []

    async def turn(event, _source, session_key, _generation):
        turns.append(event.text)
        await runner._mark_durable_active_turn(event, session_key)

    async def handler(event):
        return await (runner._handle_message(event) if event.internal else gate.wait())

    async def stop(**kwargs):
        stopped.append(len(turns))
        await real_stop(**kwargs)

    real_stop, runner.stop, runner._handle_message_with_agent = runner.stop, stop, turn
    adapter.set_message_handler(handler)
    if case == "refused":  # a hub adapter with no successor to hand the result to
        adapter.supports_overlap_restart = True
        adapter.admits_owned_work_while_draining = lambda _source=None: False
    elif case == "session_cap":
        runner._claim_active_session_slot = lambda *_args: (None, "too many sessions")
    elif case.startswith("queued"):
        await adapter.handle_message(MessageEvent(text="hi", source=make_restart_source("4242")))
    else:
        adapter.on_processing_start = lambda _event: gate.wait()

    releases, events = [_dispatch_controlled(i) for i in ids], []
    assert runner.request_restart(detached=False, via_service=True, overlap=False) is True
    for delegation_id, release in zip(ids, releases):
        release.set()
        events.append(await asyncio.to_thread(_drain_event_for, delegation_id))
    assert await runner._deliver_async_delegation_group(events) is True
    if case not in refusals:
        await asyncio.sleep(0.3)
        assert not stopped, "stopped before the turn started"
        assert await runner._deliver_async_delegation_group(events) is None  # no second turn
    if case.endswith("at_stop"):  # the turn never starts: the bound still frees the restart
        monkeypatch.setattr(adr, "_hold_clock", lambda: time.monotonic() + adr._COMPLETION_HOLD_MAX_SECONDS)
    else:
        gate.set()
    await asyncio.wait_for(runner._restart_task, timeout=20)
    assert (stopped, len(turns)) == ([int(starts)], int(starts))
    states = [ad.get_durable_delegation(i)["delivery_state"] for i in ids]
    assert states == ["delivered" if starts else "pending"] * len(ids)
    assert starts or ad.claim_completion_delivery("deleg_a", "next boot")


@pytest.mark.asyncio
@pytest.mark.parametrize("waits_in", ["_stop_delegation_typing", "on_processing_start"])
async def test_result_cancelled_before_its_turn_is_handed_back(_delegation_state, monkeypatch, waits_in):
    """Replacing an adapter cancels its scheduled turns while the gateway keeps running."""
    runner, adapter = _delivering_runner(monkeypatch)
    setattr(adapter, waits_in, lambda *_args, **_kwargs: asyncio.Event().wait())
    _dispatch_controlled("deleg_a").set()
    event = await asyncio.to_thread(_drain_event_for, "deleg_a")
    adr._clear_completion_holds()  # as after a restore: only the acceptance can hold it
    assert await runner._deliver_async_delegation_group([event]) is True
    await asyncio.sleep(0.05)
    assert adr.completion_delivery_hold_count() == 1
    await adapter.cancel_background_tasks()
    assert adr.completion_delivery_hold_count() == 0
    assert ad.claim_completion_delivery("deleg_a", "next boot")


@pytest.mark.asyncio
@pytest.mark.parametrize("handover", [False, True], ids=["service_restart", "after_handover"])
async def test_restart_waits_for_owned_delegation_and_admits_result_before_stop(
    _delegation_state, monkeypatch, handover
):
    """The child finishes uninterrupted and only its delivery lets stop() run,
    including after handover and the end of the parent turn: the overlap
    successor cannot resume a child that dies with this process."""
    runner, adapter = _delivering_runner(monkeypatch)
    runner.stop = AsyncMock()
    adapter.supports_overlap_restart = handover
    adapter.spawn_overlap_successor = AsyncMock(return_value=os.getpid())  # a dead PID gets respawned
    parent_session = "agent:main:discord:dm:4242"
    runner._running_agents[parent_session] = MagicMock()
    interrupt_fn = MagicMock()
    release = _dispatch_controlled("deleg_restart_wait", interrupt_fn=interrupt_fn)

    try:
        assert runner.request_restart(detached=False, via_service=True) is True
        assert runner._draining is True
        restart = runner._restart_task
        deadline = time.monotonic() + 5.0
        while handover and not getattr(runner, "_overlap_authority_released", False):
            assert time.monotonic() < deadline, "handover never happened"
            await asyncio.sleep(0.01)

        # The parent turn ends; its delegation is now the only work left.
        del runner._running_agents[parent_session]
        done, _ = await asyncio.wait({restart}, timeout=0.5)
        assert not done, "the gateway stopped under its running delegation"

        # The child finishes, but its result has not reached its chat yet.
        release.set()
        evt = await asyncio.to_thread(_drain_event_for, "deleg_restart_wait")
        assert evt is not None
        assert adr.owned_active_count() == 0  # record finalized, runner gone
        done, _ = await asyncio.wait({restart}, timeout=0.5)
        assert not done, "the gateway stopped with an undelivered result"
        assert runner._authoritative_active_work_count() == 1  # the delivery hold

        # The runner's own delivery settles the result; only then may stop run.
        assert await runner._deliver_async_delegation_group([evt]) is True
        await asyncio.wait_for(restart, timeout=5)
        runner.stop.assert_awaited_once_with(restart=True, detached_restart=False, service_restart=True)
        interrupt_fn.assert_not_called()
    finally:
        release.set()
        tasks = [t for t in (runner._restart_task, getattr(runner, "_overlap_successor_watch_task", None)) if t]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def test_completion_hold_expires_after_bound_and_row_stays_pending(_delegation_state, monkeypatch):
    """An undeliverable completion must not pin the process forever, nor count as delivered."""
    runner, _adapter = make_restart_runner()
    _dispatch_controlled("deleg_undeliverable").set()
    _drain_event_for("deleg_undeliverable")
    assert runner._authoritative_active_work_count() == 1
    monkeypatch.setattr(adr, "_hold_clock", lambda: time.monotonic() + adr._COMPLETION_HOLD_MAX_SECONDS)
    assert runner._authoritative_active_work_count() == 0
    assert ad.get_durable_delegation("deleg_undeliverable")["delivery_state"] == "pending"


@pytest.mark.parametrize("publisher", ["finalize", "rail"])
@pytest.mark.parametrize("put_fails", [False, True], ids=["settled_inside_put", "put_fails"])
def test_publication_leaves_no_stale_hold(_delegation_state, monkeypatch, publisher, put_fails):
    """A consumer can settle the delivery while the put is still running, and a put can fail.
    A hold registered late, or kept after a failed put, would pin the restart for the full bound."""
    completions = process_registry.completion_queue
    original_put = completions.put

    def put(evt):
        if put_fails:
            raise RuntimeError("completion queue closed")
        original_put(evt)
        assert ad.claim_completion_delivery(completions.get_nowait()["delegation_id"], "claim")
        assert ad.complete_completion_delivery("deleg_put", "claim")

    release = _dispatch_controlled("deleg_put")
    with monkeypatch.context() as patched:
        patched.setattr(completions, "put", put)
        if publisher == "rail":
            event = {"type": "async_delegation", "delegation_id": "deleg_put", "status": "completed"}
            assert ad.publish_terminal_event(event, {"status": "completed"}) is not put_fails
        else:
            release.set()
            _wait_until_finalized("deleg_put")
        assert adr.completion_delivery_hold_count() == 0
    assert ad.get_durable_delegation("deleg_put")["delivery_state"] == ("pending" if put_fails else "delivered")
    release.set()
