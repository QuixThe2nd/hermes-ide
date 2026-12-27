"""``/bg`` and its executor worker inside the restart accounting (#77184).

``_background_tasks`` used to be invisible to ``_active_work_count()``, and
cancelling the /bg coroutine only cancelled the asyncio view of its executor
work — the worker thread kept running while every count read zero. These
regressions pin all three sides: a pending /bg blocks the count, a cancelled
/bg with a live worker stays counted through the deferred-worker registry,
and the worker's delayed completion is what finally unblocks it.

The second half covers background delegations and the delivery of their results.
"""

import asyncio
import concurrent.futures
import os
import queue
import sqlite3
import threading
import time
from collections import OrderedDict
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import gateway.run as gateway_run
from gateway.completion_settlement import unsettled_completions
from gateway.platforms.event import MessageEvent, MessageType, ProcessingOutcome
from gateway.session import SessionStore
from gateway.session_transcript import TranscriptReadError
from hermes_state import AsyncSessionDB
from tests.gateway.restart_test_helpers import make_restart_runner, make_restart_source
from tests.gateway.test_overlap_handoff_outcome import KEY as HUB_KEY, world  # noqa: F401
from tests.gateway.test_queued_followup_processing_hooks import SESSION_KEY, _TwoTurnAgent, _install_fake_agent
from tools import async_delegation as ad
from tools import async_delegation_restart as adr
from tools import clarify_gateway
from tools.async_delegation_handover import record_detached_run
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
def _delegation_state(monkeypatch):
    """A clean delegation registry and completion queue. Released workers finish before both go."""
    monkeypatch.setattr(process_registry, "completion_queue", queue.Queue())
    ad._reset_for_tests()
    yield
    if ad._executor:
        ad._executor.shutdown(wait=True)
    ad._reset_for_tests()


def _dispatch_controlled(delegation_id: str, session_key: str = SESSION_KEY, **kwargs) -> threading.Event:
    """Dispatch an OWNED running delegation parked until the returned Event."""
    release = threading.Event()
    ad.dispatch_async_delegation(
        delegation_id=delegation_id, goal="hold the restart open", context=None, toolsets=None, role="leaf", model=None,
        session_key=session_key, runner=lambda: release.wait(30) and {"status": "completed", "summary": "done"}, **kwargs)
    return release


def _wait_for_status(delegation_id: str, *statuses: str) -> None:
    deadline = time.monotonic() + 5.0
    while ad._records[delegation_id]["status"] not in statuses:
        assert time.monotonic() < deadline, f"never reached {statuses}"
        time.sleep(0.01)


def _drain_event_for(delegation_id: str):
    """Pop the next result as the watcher does, once its runner is gone."""
    event = process_registry.completion_queue.get(timeout=5)
    _wait_for_status(delegation_id, "completed")
    return event


def test_finalizing_delegation_blocks_for_a_bounded_time(_delegation_state, monkeypatch):
    """A record whose result cannot be stored stays ``finalizing``: it blocks, but only up to the bound."""
    runner, _adapter = make_restart_runner()
    monkeypatch.setattr(ad, "_push_completion_event", MagicMock(side_effect=RuntimeError("ledger locked")))
    _dispatch_controlled("deleg_a").set()
    _wait_for_status("deleg_a", "finalizing")
    assert runner._authoritative_active_work_count() == 1
    monkeypatch.setattr(adr, "_hold_clock", lambda: time.monotonic() + adr._COMPLETION_HOLD_MAX_SECONDS)
    assert runner._authoritative_active_work_count() == 0


@pytest.mark.parametrize("register", ["register_background_delegation", "register_inline_wait"])
def test_external_record_never_blocks(_delegation_state, register):
    """A mission or a foreground wait has no runner here: only capacity and scale-to-zero count it."""
    runner, _adapter = make_restart_runner()
    getattr(ad, register)(delegation_id="deleg_external", session_key=SESSION_KEY)
    assert (ad.active_count(), runner._active_work_count(), runner._authoritative_active_work_count()) == (1, 0, 0)


@pytest.mark.asyncio
async def test_restart_leaves_a_recorded_detached_run_to_the_next_gateway(_delegation_state, monkeypatch):
    """Such a run has no time limit and survives this process, so nothing is gained by waiting for it. Once
    it ended, only this process has its result: storing that holds the restart like any other."""
    runner, _adapter = make_restart_runner()
    monkeypatch.setattr(process_registry, "_is_gateway", True)
    release = _dispatch_controlled("deleg_a")
    assert runner._authoritative_active_work_count() == 1
    assert record_detached_run("deleg_a", unit="hermes-harness-a.service")
    assert await asyncio.wait_for(runner._await_active_work_before_restart(), timeout=5)
    assert ad.active_count() == 1

    monkeypatch.setattr(ad, "_push_completion_event", MagicMock(side_effect=RuntimeError("ledger locked")))
    release.set()
    _wait_for_status("deleg_a", "finalizing")
    assert runner._authoritative_active_work_count() == 1


@pytest.mark.parametrize("unnamed, held", [("hermes-harness-b.service", 1), ("hermes-harness-a.service", 0)])
def test_restart_waits_for_a_detached_run_nobody_else_knows(_delegation_state, monkeypatch, unnamed, held):
    """A lane may start a second run. If the ledger cannot name it, the next gateway only knows the first
    one and would start the second again, beside the one still running. A run is noted twice, though: if
    only its details could not be added, the next gateway knows it."""
    runner, _adapter = make_restart_runner()
    monkeypatch.setattr(process_registry, "_is_gateway", True)
    release = _dispatch_controlled("deleg_a")
    assert record_detached_run("deleg_a", unit="hermes-harness-a.service")
    with patch.object(ad, "_update_delivery", side_effect=sqlite3.OperationalError("database is locked")):
        assert not record_detached_run("deleg_a", unit=unnamed)
    assert runner._authoritative_active_work_count() == held
    release.set()


@pytest.mark.asyncio
async def test_delegation_probe_failure_keeps_the_drain_blocked_then_heals(_delegation_state, monkeypatch, tmp_path):
    """An unreadable registry is work that cannot be proven absent: it holds the whole restart,
    which proceeds once the probe answers zero again. Only the tolerant count reads it as zero."""
    runner, _adapter = _turn_runner(monkeypatch, tmp_path)
    runner.stop = AsyncMock()
    monkeypatch.setattr(adr, "owned_active_count", MagicMock(side_effect=RuntimeError("registry unreadable")))
    assert (runner._active_work_count(), runner._probed_active_work_count()) == (0, None)
    assert runner.request_restart() is True
    await asyncio.sleep(0.3)  # many drain iterations under the failed probe
    runner.stop.assert_not_called()
    monkeypatch.setattr(adr, "owned_active_count", lambda: 0)
    await asyncio.wait_for(runner._restart_task, timeout=5)
    runner.stop.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["slow_hook", "batched", "queued", "refused", "after_handover", "session_cap",
                                  "starting_at_stop", "queued_at_stop"])
async def test_accepted_result_settles_with_its_turn(_delegation_state, monkeypatch, tmp_path, case):
    """The restart waits for a running child, even after the handover, as no successor can resume it.
    Then it waits for the result's turn. A result whose turn never starts is left to a running gateway."""
    runner, adapter = _turn_runner(monkeypatch, tmp_path)
    ids = ["deleg_a", "deleg_b"] if case == "batched" else ["deleg_a"]
    refused = case in ("refused", "after_handover", "session_cap")
    starts = not refused and not case.endswith("at_stop")
    gate, turns, stopped, interrupt = asyncio.Event(), _GatedAgent.calls, [], MagicMock()
    _GatedAgent.gate.set()

    async def handler(event):
        return await runner._handle_message(event) if event.internal else await gate.wait() and None

    async def stop(**kwargs):
        stopped.append(len(turns))
        if case.endswith("at_stop"):
            await real_stop(**kwargs)

    real_stop, runner.stop = runner.stop, stop
    adapter.set_message_handler(handler)
    if case == "session_cap":
        runner._claim_active_session_slot = lambda *_args: (None, "too many sessions")
    elif refused:  # a hub adapter that finds no hub to hand the result to
        adapter.supports_overlap_restart = True
        adapter.spawn_overlap_successor = AsyncMock(return_value=os.getpid())  # a dead PID gets respawned
    elif case.startswith("queued"):
        await adapter.handle_message(MessageEvent(text="hi", source=make_restart_source("4242")))
    else:
        adapter.on_processing_start = lambda _event: gate.wait()

    releases, events = [_dispatch_controlled(i, interrupt_fn=interrupt) for i in ids], []
    assert runner.request_restart(detached=False, via_service=True, overlap=case == "after_handover") is True
    await asyncio.sleep(0.3)
    assert not stopped, "stopped under a running delegation"
    assert getattr(runner, "_overlap_authority_released", False) is (case == "after_handover")
    for delegation_id, release in zip(ids, releases):
        release.set()
        events.append(await asyncio.to_thread(_drain_event_for, delegation_id))
    assert (adr.owned_active_count(), runner._active_work_count()) == (0, len(ids))  # held by the results alone
    assert await runner._deliver_async_delegation_group(events) is True
    if not refused:
        await asyncio.sleep(0.3)
        assert not stopped, "stopped before the turn started"
        assert await runner._deliver_async_delegation_group(events) is None  # no second turn
    if case.endswith("at_stop"):  # the turn never starts: the bound still frees the restart
        monkeypatch.setattr(adr, "_hold_clock", lambda: time.monotonic() + adr._COMPLETION_HOLD_MAX_SECONDS)
    else:
        gate.set()
    await asyncio.wait_for(runner._restart_task, timeout=20)
    assert (stopped, len(turns), interrupt.called) == ([int(starts)], int(starts), False)
    assert {ad.get_durable_delegation(i)["delivery_state"] for i in ids} == {"delivered" if starts else "pending"}
    assert starts or ad.claim_completion_delivery("deleg_a", "next boot")


class _GatedAgent(_TwoTurnAgent):
    """A live agent: its first turn runs until released, then reports who interrupted it."""

    def run_conversation(self, message, **kwargs):
        result = super().run_conversation(message, **kwargs)
        if len(self.calls) == 1:
            self.gate.wait(20)
            result |= {"interrupted": bool(self.asked), "interrupt_message": "".join(self.asked[-1:])}
        return result

    def interrupt(self, message=None, **_kwargs):
        self.asked.append(message)


def _use_gated_agent(monkeypatch, home):
    _install_fake_agent(monkeypatch, home, _GatedAgent)
    for name, value in (("calls", []), ("asked", []), ("gate", threading.Event())):
        monkeypatch.setattr(_GatedAgent, name, value, raising=False)


def _turn_runner(monkeypatch, tmp_path):
    """A restart runner that settles completions, and whose turns run for real, down to the stub agent."""
    monkeypatch.setattr(gateway_run, "_RESTART_WAIT_RETRY_SLEEP_S", 0.01)
    runner, adapter = make_restart_runner()
    _use_gated_agent(monkeypatch, tmp_path)
    vars(runner).update(_provider_routing={}, _prefill_messages=[], _ephemeral_system_prompt="", _reasoning_config=None,
                        _fallback_model=None, session_store=SessionStore(tmp_path, runner.config),
                        _completion_delivery_lock=threading.Lock(), _completion_deliveries_inflight=set(),
                        _completion_deliveries_delivered=OrderedDict(), _completion_delivery_retention=16)
    runner._session_db = AsyncSessionDB(runner.session_store._db)
    adapter.set_message_handler(runner._handle_message)
    return runner, adapter


async def _start_live_turn(runner, adapter):
    source = make_restart_source("4242")
    await adapter.handle_message(MessageEvent(text="first", source=source, message_id="1"))
    while not any(isinstance(agent, _GatedAgent) for agent in runner._running_agents.values()):
        await asyncio.sleep(0.01)
    return source


async def _accept_result(runner, name="deleg_a", **fields):
    _dispatch_controlled(name, **fields).set()
    event = await asyncio.to_thread(_drain_event_for, name)
    adr._completion_holds.clear()  # as after a restore: only the acceptance can hold it
    assert await runner._deliver_async_delegation_group([event]) is True


async def _turns_when_idle(runner, adapter):
    """Release the agent, wait for every turn, and name each one by the text the agent received."""
    _GatedAgent.gate.set()
    for _ in range(200):
        await asyncio.sleep(0.05)
        if not (adr.completion_delivery_hold_count() or adapter._active_sessions or runner._running_agents):
            break
    return ["result" if "deleg_a" in text else text for text in _GatedAgent.calls]


async def _watch(runner, until=None):
    """Run this process's own result watcher until the condition holds, or for a few ticks."""
    sleep, ticks = asyncio.sleep, [0]

    async def no_start_delay(delay, *args):
        ticks[0] += delay == 0.05
        await sleep(delay if delay != 3 else 0, *args)

    runner._running = True
    with patch.object(asyncio, "sleep", no_start_delay):
        watcher, deadline = asyncio.create_task(runner._async_delegation_watcher(interval=0.05)), time.monotonic() + 8
        while time.monotonic() < deadline and not (until() if until else ticks[0] > 3):
            await sleep(0.01)
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)


def _delivery_state():
    return ad.get_durable_delegation("deleg_a")["delivery_state"]


@pytest.mark.asyncio
async def test_returned_result_reaches_the_successor_that_already_started(_delegation_state, world, monkeypatch, tmp_path):  # noqa: F811
    """Overlap restart: a child finishes while the old process drains behind a live turn, after the
    successor read the ledger. The old process hands the result back, and the successor runs it once."""
    _use_gated_agent(monkeypatch, tmp_path)
    old, new, new_queue = world.generation("old").attach(), world.generation("new"), queue.Queue()
    for process in (old, new):
        del process.runner._handle_message_with_agent  # real turns, down to the stub agent
    await world.hub.receive("first")
    while not _GatedAgent.calls:
        await asyncio.sleep(0.01)
    release = _dispatch_controlled("deleg_a", HUB_KEY)
    old.drain().adapter.mark_overlap_successor_ready()
    assert ad.restore_undelivered_completions(new_queue) == 0
    new.attach()
    release.set()
    await _watch(old.runner, until=lambda: HUB_KEY in old.adapter._pending_messages)
    _GatedAgent.gate.set()
    while unsettled_completions(old.runner):
        await asyncio.sleep(0.01)
    await _watch(old.runner)
    assert (process_registry.completion_queue.qsize(), _delivery_state()) == (0, "pending")  # it drains: not its job
    monkeypatch.setattr(process_registry, "completion_queue", new_queue)
    await _watch(new.runner, until=lambda: _delivery_state() == "delivered")
    await _watch(new.runner)
    assert ["deleg_a" in text for text in _GatedAgent.calls] == [False, True]
    assert (new_queue.qsize(), ad.get_durable_delegation("deleg_a")["delivery_attempts"]) == (0, 1)


@pytest.mark.asyncio
async def test_result_refused_by_the_session_cap_is_retried_at_a_growing_distance(_delegation_state, monkeypatch, tmp_path):
    """The process that refused it offers it again, without a notice in the chat or a spent attempt."""
    runner, adapter = _turn_runner(monkeypatch, tmp_path)
    _GatedAgent.gate.set()
    now, refusals, claim_slot = [time.time()], [], runner._claim_active_session_slot
    monkeypatch.setattr("time.time", lambda: now[0])
    runner._claim_active_session_slot = lambda *_args: refusals.append(1) or (None, "too many sessions")
    await _accept_result(runner)
    for pause in (1, 2, 4):
        await _watch(runner)
        seen = len(refusals)
        now[0] += pause - 0.5
        await _watch(runner)
        assert len(refusals) == seen, f"retried before its {pause}s pause"
        now[0] += 0.5
        await _watch(runner, until=lambda: len(refusals) > seen)
        assert len(refusals) == seen + 1
    assert (adapter.sent, _GatedAgent.calls) == ([], [])
    runner._claim_active_session_slot = claim_slot
    now[0] += 8
    await _watch(runner, until=lambda: _delivery_state() == "delivered")
    assert await _turns_when_idle(runner, adapter) == ["result"]
    assert ad.get_durable_delegation("deleg_a")["delivery_attempts"] == 1


@pytest.mark.asyncio
async def test_refused_result_of_a_detached_run_keeps_its_pause_when_its_gateway_dies(
        _delegation_state, monkeypatch, tmp_path):
    """The gateway after it offers the result like any other one: when the pause is over, and once."""
    runner, adapter = _turn_runner(monkeypatch, tmp_path)
    _GatedAgent.gate.set()
    monkeypatch.setattr(process_registry, "_is_gateway", True)
    now = [time.time()]
    monkeypatch.setattr("time.time", lambda: now[0])
    release = _dispatch_controlled("deleg_a")
    assert record_detached_run("deleg_a", unit="hermes-harness-a.service")
    release.set()
    await asyncio.to_thread(_drain_event_for, "deleg_a")
    with ad._transaction() as conn:  # refused three times by a process that is gone
        conn.execute("UPDATE async_delegations SET delivery_returns=3, owner_started_at=1")
    await _watch(runner)
    assert ad.get_durable_delegation("deleg_a")["delivery_attempts"] == 0
    now[0] += 4
    await _watch(runner, until=lambda: _delivery_state() == "delivered")
    assert await _turns_when_idle(runner, adapter) == ["result"]
    assert ad.get_durable_delegation("deleg_a")["delivery_attempts"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("state, notice", [
    ("session_cap", "active session limit"), ("idle_drain", "not accepting new work"),
    ("busy_drain", "not accepting another turn")])
async def test_only_a_user_is_told_of_a_refusal(_delegation_state, monkeypatch, tmp_path, state, notice):
    """A refused result is offered again, so the chat sees neither a notice nor the mark of a finished turn."""
    runner, adapter = _turn_runner(monkeypatch, tmp_path)
    adapter.on_processing_complete = AsyncMock()
    if state == "session_cap":
        runner.config.max_concurrent_sessions = 1
        runner._running_agents["another chat"] = MagicMock()
    elif state == "busy_drain":  # a reconnect replaced the adapter under a live turn
        await _start_live_turn(runner, adapter)
        adapter._active_sessions.clear()
    adapter.supports_overlap_restart = runner._draining = state != "session_cap"
    await _accept_result(runner)
    while unsettled_completions(runner) or adapter._active_sessions:
        await asyncio.sleep(0.01)
    row, (_event, outcome) = ad.get_durable_delegation("deleg_a"), adapter.on_processing_complete.await_args.args
    assert (adapter.sent, row["delivery_state"], row["delivery_attempts"]) == ([], "pending", 0)
    assert outcome is ProcessingOutcome.DEFERRED
    await adapter.handle_message(MessageEvent(text="user", source=make_restart_source("4242"), message_id="2"))
    while adapter._active_sessions:
        await asyncio.sleep(0.01)
    assert len(adapter.sent) == 1 and notice in adapter.sent[0]
    runner._running_agents.pop("another chat", None)
    assert await _turns_when_idle(runner, adapter) == ["first"] * (state == "busy_drain")


@pytest.mark.asyncio
@pytest.mark.parametrize("case", [
    "runs", "stopped_while_resolving", "route_changed", "history_unreadable", "rescued_history_unreadable",
    "taken_back_while_the_agent_is_built", "_stop_delegation_typing", "on_processing_start"])
async def test_only_a_turn_that_receives_the_result_delivers_it(_delegation_state, monkeypatch, tmp_path, case):
    """A turn can end before its agent starts. The agent never saw the result, so it is offered again."""
    runner, adapter = _turn_runner(monkeypatch, tmp_path)
    store, turn, source = runner.session_store, runner._handle_message_with_agent, make_restart_source("4242")
    parent, lookup = store.get_or_create_session(source).session_id, runner._session_db.get_session

    async def stop_during_lookup(session_id):
        runner._invalidate_session_run_generation(SESSION_KEY, reason="stop")
        return await lookup(session_id)

    async def reroute_then_run(*args):
        runner._session_key_for_source = lambda _source: "agent:main:discord:dm:other"
        return await turn(*args)

    def take_back(_agent, **_kwargs):
        for settlement in unsettled_completions(runner):
            settlement.close("return")

    if case.startswith("taken_back"):  # what stop() does with every result still waiting
        monkeypatch.setattr(_GatedAgent, "__init__", take_back)
    elif case == "stopped_while_resolving":
        store._db.create_session(parent := "older", source="discord")
        runner._session_db.get_session = stop_during_lookup
    elif case == "route_changed":
        runner._handle_message_with_agent = reroute_then_run
    elif case.endswith("history_unreadable"):
        store.load_transcript = MagicMock(side_effect=TranscriptReadError(parent))
    elif case != "runs":  # the turn is cancelled while it waits in this step
        setattr(adapter, case, lambda *_args, **_kwargs: asyncio.Event().wait())
    if case.startswith("rescued"):  # left in the queue of an idle session until the user writes
        runner._running_agents[SESSION_KEY] = gateway_run._AGENT_PENDING_SENTINEL
    await _accept_result(runner, parent_session_id=parent)
    if case.startswith("rescued"):
        await asyncio.sleep(0.2)
        del runner._running_agents[SESSION_KEY]
        await adapter.handle_message(MessageEvent(text="user", source=source, message_id="2"))
    elif hasattr(adapter, case):  # replacing an adapter cancels its scheduled turns
        await asyncio.sleep(0.05)
        await adapter.cancel_background_tasks()
    assert await _turns_when_idle(runner, adapter) == ["result"] * (case == "runs")
    state, held = ad.get_durable_delegation("deleg_a")["delivery_state"], adr.completion_delivery_hold_count()
    assert (state, held) == ("delivered" if case == "runs" else "pending", 0)
    assert case == "runs" or ad.claim_completion_delivery("deleg_a", "next boot")


@pytest.mark.asyncio
@pytest.mark.parametrize("case, turns", [
    ("alone", ["first", "result"]), ("user_queues", ["first", "user", "result"]), ("hub_draining", ["first"]),
    ("user_interrupts", ["first", "user", "result"]), ("text_refused", ["first"]), ("queue_full", ["first"])])
async def test_result_waits_for_the_live_turn(_delegation_state, monkeypatch, tmp_path, case, turns):
    """A reconnect replaced the adapter under a live turn, so the result reaches the runner's busy path.
    It runs after that turn and after the user's own message, or it stays pending."""
    runner, adapter = _turn_runner(monkeypatch, tmp_path)
    source = await _start_live_turn(runner, adapter)
    adapter._active_sessions.clear()
    if case == "hub_draining":
        adapter.supports_overlap_restart = runner._draining = True
        adapter.admits_owned_work_while_draining = lambda _source=None: True
    elif case == "text_refused":  # the follow-up lane gets no text to run
        runner._prepare_inbound_message_text = AsyncMock(return_value=None)
    elif case == "queue_full":
        runner._BUSY_QUEUE_MAX_PENDING = 0
    await _accept_result(runner)
    await asyncio.sleep(0.2)
    interrupts, held = list(_GatedAgent.asked), adr.completion_delivery_hold_count()
    message = MessageEvent(text="user", source=source, message_id="2")
    if case == "user_queues":
        adapter._pending_messages[SESSION_KEY] = message
    elif case == "user_interrupts":
        await runner._handle_message(message)
    assert await _turns_when_idle(runner, adapter) == turns
    assert _delivery_state() == ("delivered" if "result" in turns else "pending")
    assert (interrupts, held) == ([], int(case != "queue_full"))


@pytest.mark.asyncio
@pytest.mark.parametrize("reset, state", [("idle", "delivered"), ("/new", "dropped")])
async def test_reset_hands_queued_results_back(_delegation_state, monkeypatch, tmp_path, reset, state):
    """A reset empties the queue. The results in it still belong to the chat after an idle reset, but
    not after /new, which ended the conversation that asked for them."""
    runner, adapter = _turn_runner(monkeypatch, tmp_path)
    source, names = await _start_live_turn(runner, adapter), ["deleg_a", "deleg_b"]
    adapter.set_busy_session_handler(runner._handle_active_session_busy_message)
    adapter._pending_messages[SESSION_KEY] = MessageEvent(text="user", source=source, message_id="2")
    parent = runner.session_store.get_or_create_session(source).session_id
    for name in names:
        await _accept_result(runner, name, parent_session_id=parent)
    while len(runner._overflow_queue(SESSION_KEY)) < 2:
        await asyncio.sleep(0.01)
    if reset == "/new":
        await adapter.handle_message(MessageEvent(text=reset, source=source, message_id="3"))
    else:
        await runner._session_db.end_session(parent, reset)
        runner._clear_conversation_scope(SESSION_KEY, reason="auto_reset")
    _GatedAgent.gate.set()

    def outcome():
        return [(ad.get_durable_delegation(name)["delivery_state"], sum(name in text for text in _GatedAgent.calls))
                for name in names]

    await _watch(runner, until=lambda: {settled for settled, _ in outcome()} == {state})
    await _turns_when_idle(runner, adapter)
    assert outcome() == [(state, int(state == "delivered"))] * 2
    assert (unsettled_completions(runner), adr.completion_delivery_hold_count()) == ([], 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [MessageType.PHOTO, MessageType.TEXT])
async def test_a_users_follow_up_never_replaces_a_staged_result(monkeypatch, tmp_path, kind):
    """The queue stages its next event in the slot that a user's photo or early text merges into."""
    runner, adapter = _turn_runner(monkeypatch, tmp_path)
    source = make_restart_source("4242")
    runner._running_agents[SESSION_KEY] = gateway_run._AGENT_PENDING_SENTINEL
    adapter._pending_messages[SESSION_KEY] = result = MessageEvent(text="result", source=source, internal=True)
    message = MessageEvent(text="user", source=source, message_id="2", message_type=kind)
    await runner._handle_message(message)
    assert adapter._pending_messages[SESSION_KEY] is result and result.text == "result"
    assert runner._overflow_queue(SESSION_KEY) == [message]


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt", ["clarify", "update"])
async def test_result_does_not_answer_a_prompt_meant_for_the_user(_delegation_state, monkeypatch, tmp_path, prompt):
    """A question or an /update prompt waits for the user. A result arriving meanwhile gets its own turn."""
    runner, adapter = _turn_runner(monkeypatch, tmp_path)
    monkeypatch.setattr(gateway_run, "_hermes_home", tmp_path)
    adapter.set_busy_session_handler(runner._handle_active_session_busy_message)
    waiting = runner._session_state(SESSION_KEY).persistent
    waiting.update_prompt_pending = prompt == "update"
    if prompt == "clarify":
        await _start_live_turn(runner, adapter)
        clarify_gateway.register("ask", SESSION_KEY, "Which one?", None)
    await _accept_result(runner)
    await asyncio.sleep(0.2)
    assert waiting.update_prompt_pending or clarify_gateway.clear_session(SESSION_KEY)
    assert await _turns_when_idle(runner, adapter) == ["first"] * (prompt == "clarify") + ["result"]
    assert ad.get_durable_delegation("deleg_a")["delivery_state"] == "delivered"


@pytest.mark.parametrize("publisher", ["finalize", "rail"])
@pytest.mark.parametrize("put_fails", [False, True], ids=["settled_inside_put", "put_fails"])
def test_publication_leaves_no_stale_hold(_delegation_state, monkeypatch, publisher, put_fails):
    """A consumer can settle the delivery while the put is still running, and a put can fail.
    A hold registered late, or kept after a failed put, would pin the restart for the full bound."""
    def put(_event):
        if put_fails:
            raise RuntimeError("completion queue closed")
        assert ad.claim_completion_delivery("deleg_a", "claim") and ad.complete_completion_delivery("deleg_a", "claim")

    monkeypatch.setattr(process_registry.completion_queue, "put", put)
    release = _dispatch_controlled("deleg_a")
    if publisher == "rail":
        event = {"type": "async_delegation", "delegation_id": "deleg_a", "status": "completed"}
        assert ad.publish_terminal_event(event, {"status": "completed"}) is not put_fails
    else:
        release.set()
        _wait_for_status("deleg_a", "completed")
    assert adr.completion_delivery_hold_count() == 0
    assert ad.get_durable_delegation("deleg_a")["delivery_state"] == ("pending" if put_fails else "delivered")
    release.set()
