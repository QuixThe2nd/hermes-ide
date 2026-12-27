"""Tests for gateway /goal verdict-message delivery.

The judge verdict message ("✓ Goal achieved", "⏸ budget exhausted", etc.)
must reach the user after each turn. Before this fix the code checked
``hasattr(adapter, "send_message")`` — but adapters expose ``send()``,
never ``send_message``, so the check always evaluated False and users
never saw verdicts. This test locks in the fix.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.session import SessionEntry, SessionSource, build_session_key


@pytest.fixture()
def hermes_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(home))

    from hermes_cli import goals

    goals._DB_CACHE.clear()
    # Pre-warm the SessionDB cache from this SYNC context. The tests call
    # GoalManager.set() on the event-loop thread, where _get_session_db()
    # refuses to construct SessionDB inline (loop-liveness guard) and only
    # waits _DB_BOOTSTRAP_LOOP_WAIT_S for a background bootstrap. On a loaded
    # CI runner the init overruns that window, the goal write is silently
    # dropped by design, and the continuation path no-ops — the recurring
    # sends == [] flake. Warming here uses the direct construction path, so
    # the loop-thread set() always finds a cached DB.
    goals._get_session_db()
    yield home
    goals._DB_CACHE.clear()


def _make_source() -> SessionSource:
    return SessionSource(
        platform=Platform.DISCORD,
        user_id="u1",
        chat_id="c1",
        user_name="tester",
        chat_type="dm",
    )


class _RecordingAdapter:
    """Minimal adapter that records send() invocations."""

    def __init__(self) -> None:
        self._pending_messages: dict = {}
        self.sends: list[dict] = []

    async def send(self, chat_id: str, content: str, reply_to=None, metadata=None):
        self.sends.append({"chat_id": chat_id, "content": content, "metadata": metadata})

        class _R:
            success = True
            message_id = "mock-msg"

        return _R()


def _make_runner_with_adapter(session_id: str = None):
    from gateway.run import GatewayRunner
    import uuid

    runner = object.__new__(GatewayRunner)
    runner.config = GatewayConfig(
        platforms={Platform.DISCORD: PlatformConfig(enabled=True, token="***")},
    )
    runner.adapters = {}
    runner._running_agents = {}
    runner._running_agents_ts = {}
    runner._queued_events = {}

    src = _make_source()
    # Default to a unique session_id so parallel runs
    # don't see each other's GoalManager state (DEFAULT_DB_PATH gets frozen at
    # module-import time, defeating per-test HERMES_HOME monkeypatches).
    session_entry = SessionEntry(
        session_key=build_session_key(src),
        session_id=session_id or f"goal-sess-{uuid.uuid4().hex[:8]}",
        created_at=datetime.now(),
        updated_at=datetime.now(),
        platform=Platform.DISCORD,
        chat_type="dm",
    )

    runner.session_store = MagicMock()
    runner.session_store.get_or_create_session.return_value = session_entry
    runner.session_store._generate_session_key.return_value = build_session_key(src)

    adapter = _RecordingAdapter()
    runner.adapters[Platform.DISCORD] = adapter
    return runner, adapter, session_entry, src


async def _drain_until(condition, timeout=5.0):
    """Yield to the event loop until ``condition()`` is truthy (bounded).

    The goal-continuation path finishes its sends/enqueues on spawned tasks;
    a fixed 0.05s sleep raced them on loaded CI runners (#88975). Returns as
    soon as the condition holds — the asserts after the call stay exact.
    """
    deadline = asyncio.get_event_loop().time() + timeout
    while not condition() and asyncio.get_event_loop().time() < deadline:
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_goal_verdict_continue_enqueues_continuation(hermes_home):
    """When the judge says continue, both the 'continuing' status and the
    continuation-prompt event must be delivered. The continuation prompt is
    routed through the adapter's pending-messages FIFO so the goal loop
    proceeds on the next turn."""
    runner, adapter, session_entry, src = _make_runner_with_adapter()

    from hermes_cli.goals import GoalManager

    mgr = GoalManager(session_entry.session_id)
    mgr.set("polish the docs")

    with patch("hermes_cli.goals.judge_goal", return_value=("continue", "still needs work", False, None, False)):
        await runner._post_turn_goal_continuation(
            session_entry=session_entry,
            source=src,
            final_response="here's a partial edit",
        )
        await _drain_until(lambda: adapter.sends and adapter._pending_messages)

    # Status line sent back
    assert len(adapter.sends) == 1
    assert "Continuing toward goal" in adapter.sends[0]["content"]
    # Continuation prompt enqueued for next turn
    assert adapter._pending_messages, "continuation prompt must be enqueued in pending_messages"


@pytest.mark.asyncio
async def test_goal_verdict_budget_exhausted_sends_pause(hermes_home):
    """When the budget is exhausted, a '⏸ Goal paused' message must be sent
    and no further continuation enqueued."""
    runner, adapter, session_entry, src = _make_runner_with_adapter()

    from hermes_cli.goals import GoalManager, save_goal

    mgr = GoalManager(session_entry.session_id, default_max_turns=2)
    state = mgr.set("tiny goal", max_turns=2)
    state.turns_used = 2
    save_goal(session_entry.session_id, state)

    with patch("hermes_cli.goals.judge_goal", return_value=("continue", "keep going", False, None, False)):
        await runner._post_turn_goal_continuation(
            session_entry=session_entry,
            source=src,
            final_response="still partial",
        )
        await _drain_until(lambda: adapter.sends)

    assert len(adapter.sends) == 1
    content = adapter.sends[0]["content"]
    assert "paused" in content.lower()
    assert "turns used" in content.lower()
    # No continuation enqueued when budget is exhausted
    assert not adapter._pending_messages


@pytest.mark.asyncio
@pytest.mark.parametrize("release", ["completion", "timeout"])
async def test_goal_waits_for_last_owned_completion(hermes_home, monkeypatch, request, release):
    from concurrent.futures import Future
    from queue import Queue

    from hermes_cli import goals
    from tools import async_delegation as ad
    from tools.process_registry import process_registry

    runner, adapter, entry, src = _make_runner_with_adapter()
    sid = entry.session_id
    goals.GoalManager(sid).set("integrate both results")
    # Admit real workers but run their bodies synchronously in completion order.
    workers = []

    def submit(fn):
        future = Future()
        request.addfinalizer(future.cancel)
        workers.append(lambda: future.set_result(fn()))
        return future

    monkeypatch.setattr(ad, "_get_executor", lambda n: MagicMock(submit=submit))
    monkeypatch.setattr(ad, "_records", {})
    monkeypatch.setattr(process_registry, "completion_queue", Queue())
    routing = dict(session_key=entry.session_key, parent_session_id=sid)
    lane = ad.dispatch_background_delegation(
        tool="delegate_backend_dev", result_kind=ad.RESULT_KIND_LANE, goal="build",
        runner=lambda: {"summary": "built"}, **routing)
    native = ad.dispatch_async_delegation_batch(
        goals=["review"], context=None, toolsets=None, role="leaf", model=None,
        runner=lambda: {"results": [{"status": "completed", "summary": "reviewed"}]}, **routing)
    assert lane["status"] == native["status"] == "dispatched"
    ad.register_background_delegation(delegation_id="other", session_key=entry.session_key,
                                      parent_session_id="previous-session")

    async def turn(text, *events):
        await runner._post_turn_goal_continuation(session_entry=entry, source=src, final_response=text,
                                                  delegation_events=events)
        return goals.load_goal(sid)

    now = goals.time.time()
    monkeypatch.setattr(goals, "time", MagicMock(time=lambda: now))
    with patch.object(goals, "judge_goal", wraps=goals.judge_goal) as judge, \
            patch.object(goals, "_call_goal_judge_llm", return_value='{"verdict":"continue"}'):
        state = await turn("dispatched")
        judge.assert_not_called()
        assert state.turns_used == 0 and state.waiting_since == now
        assert state.waiting_until == now + goals._MAX_BARRIER_WAIT_S
        now = state.waiting_until - 1
        workers[0]()
        first = process_registry.completion_queue.get_nowait()
        state2 = await turn(first["summary"], first)
        judge.assert_not_called()
        assert state2.waiting_until == state.waiting_until
        assert state2.turns_used == 0 and state2.last_verdict is None
        assert not adapter.sends and not adapter._pending_messages
        if release == "timeout":
            for count, text in enumerate(("expired", "next turn"), 1):
                now += 1
                state = await turn(text)
                assert judge.call_count == state.turns_used == count and not state.waiting_until
                assert ad._records[native["delegation_id"]]["status"] in ad._LIVE_STATES
            return
        workers[1]()
        last = process_registry.completion_queue.get_nowait()
        state = await turn(last["results"][0]["summary"], last)
        judge.assert_called_once()
        assert judge.call_args.args[1] == "reviewed"
        assert state.turns_used == 1 and not state.waiting_until
        await _drain_until(lambda: adapter.sends and adapter._pending_messages)
        assert len(adapter.sends) == 1 and adapter._pending_messages


@pytest.mark.asyncio
@pytest.mark.parametrize("fallback", [False, True])
@pytest.mark.parametrize("delivery", ["individual", "restart", "group"])
async def test_only_last_owned_event_judges_even_if_both_already_finished(hermes_home, monkeypatch, fallback, delivery):
    from concurrent.futures import Future
    from queue import Queue
    from unittest.mock import AsyncMock

    from hermes_cli import goals
    from tools import async_delegation as ad
    from tools.process_registry import process_registry

    runner, adapter, entry, src = _make_runner_with_adapter()
    runner._take_pending_auto_goal_decision = AsyncMock(return_value=None)
    runner._build_process_event_source = lambda evt: src
    runner._resolve_injection_adapter = lambda *args: adapter
    monkeypatch.setattr("gateway.wake.adapter_supports_push", lambda adapter: True)
    admitted = AsyncMock()
    monkeypatch.setattr("gateway.wake.admit_internal_event", admitted)
    monkeypatch.setattr(ad, "_records", {})
    monkeypatch.setattr(process_registry, "completion_queue", Queue())
    if fallback:
        monkeypatch.setattr("tools.workstart_bridge._invoke", lambda *args: None)
    workers = []

    def submit(fn):
        future = Future()
        workers.append(lambda: future.set_result(fn()))
        return future

    monkeypatch.setattr(ad, "_get_executor", lambda n: MagicMock(submit=submit))
    routing = dict(session_key=entry.session_key, parent_session_id=entry.session_id, max_async_children=4)
    mgr = goals.GoalManager(entry.session_id)
    for _ in range(2):
        mgr.set("same text")
        ad.dispatch_background_delegation(tool="delegate_backend_dev", result_kind=ad.RESULT_KIND_LANE,
            goal="build", runner=lambda: {"status": "cancelled"}, **routing)
        ad.dispatch_async_delegation_batch(goals=["review"], context=None, toolsets=None, role="leaf",
            model=None, runner=lambda: {"results": [{"status": "failed"}]}, **routing)

    async def deliver(evt, response):
        assert await runner._inject_watch_notification("result", evt)
        await runner._run_post_turn_hooks(event=admitted.await_args.args[1], agent_result=response,
                                          source=src, is_internal=True)

    with patch.object(goals, "judge_goal", return_value=("continue", "more", False, None, False)) as judge:
        for worker in reversed(workers):
            worker()
        failed, cancelled, old_native, old_lane = [process_registry.completion_queue.get_nowait() for _ in workers]
        await runner._run_post_turn_hooks(agent_result="dispatch", source=src, is_internal=False)
        judge.assert_not_called()
        if delivery == "restart":
            ad._records.clear()
            restored = Queue()
            assert ad.restore_undelivered_completions(restored) == 4
            replay = {e["delegation_id"]: e for e in restored.queue}
            failed, cancelled = (replay[e["delegation_id"]] for e in (failed, cancelled))
        if delivery == "group":
            # A previous goal can own the primary; both current results are siblings.
            import threading
            runner._completion_delivery_lock = threading.Lock()
            runner._completion_deliveries_inflight = set()
            runner._completion_deliveries_delivered = {}
            runner._completion_delivery_retention = 10
            runner._preflight_completion_delivery = AsyncMock(return_value=runner._CompletionClaim())
            assert await runner._deliver_completion_notification_scoped(
                "group", old_native, sibling_claims=[(failed, ""), (cancelled, "")])
            await runner._run_post_turn_hooks(event=admitted.await_args.args[1], agent_result="integrated",
                                              source=src, is_internal=True)
        else:
            for evt in (old_native, failed, failed, old_lane):
                await deliver(evt, "partial")
                judge.assert_not_called()
            await deliver(cancelled, "integrated")
        for evt in (cancelled, failed, old_native):
            await deliver(evt, "duplicate")
        judge.assert_called_once()
        assert judge.call_args.args[1] == "integrated" and goals.load_goal(entry.session_id).turns_used == 1


@pytest.mark.asyncio
async def test_backend_output_keeps_only_its_goal_silent_for_41_minutes(hermes_home, monkeypatch):
    import json
    import os
    import sys
    from queue import Queue
    from threading import Event

    from hermes_cli import goals
    from tools import async_delegation as ad, delegate_lane_tool as lanes, delegate_tool_omp as omp
    from tools.agent_dispatch_context import bound_agent_dispatch_context
    from tools.process_registry import process_registry
    from tools.registry import registry

    runner, adapter, entry, src = _make_runner_with_adapter()
    sid = entry.session_id
    goals.GoalManager(sid).set("integrate backend")
    other = goals.GoalManager("other")
    other.set("recover if stuck")
    paths, release = Queue(), Event()
    monkeypatch.setattr(ad, "_records", {})
    monkeypatch.setattr(process_registry, "completion_queue", Queue())
    monkeypatch.setattr(lanes, "_cfg", lambda: {"omp": {"binary": sys.executable}})
    monkeypatch.setattr(omp, "_litellm_api_key", lambda config: "test")

    def run(argv, *args, **kwargs):
        paths.put(Path(argv[argv.index("--session-dir") + 1]) / "worker.jsonl")
        assert release.wait(15)
        return omp._Completed(0, '{"type":"turn_end","message":{"content":[{"text":"built"}]}}', "")

    monkeypatch.setattr(omp, "_run_omp_process", run)

    async def turn(text, *events):
        await runner._post_turn_goal_continuation(session_entry=entry, source=src, final_response=text,
                                                  delegation_events=events)

    transcripts = {}
    with patch.object(goals, "judge_goal", return_value=("done", "ok", False, None, False)) as judge:
        try:
            for owner in (sid, other.session_id):
                with bound_agent_dispatch_context(MagicMock(session_id=owner)):
                    handle = json.loads(registry.dispatch(
                        "delegate_backend_dev", {"task": "build", "workdir": str(hermes_home)}))
                    assert handle["status"] == "dispatched"
                transcripts[owner] = paths.get(timeout=5)
            start = int(goals.time.time()) + 1
            monkeypatch.setattr(goals, "time", MagicMock(time=lambda: start))
            await turn("started")
            other.evaluate_after_turn("started")
            transcript = transcripts[sid]
            transcript.write_text('{"type":"message"}\n')
            os.utime(transcript, (start + 1200, start + 1200))
            goals.time.time = lambda: start + 41 * 60
            await turn("still building")
            judge.assert_not_called()
            assert not adapter.sends and not adapter._pending_messages and goals.load_goal(sid).turns_used == 0
            assert other.evaluate_after_turn("silent worker")["status"] == "done"
            judge.reset_mock()
        finally:
            release.set()
            events = [process_registry.completion_queue.get(timeout=5) for _ in transcripts]
        result = next(event for event in events if event["parent_session_id"] == sid)
        assert "built" in result["summary"]
        await turn(result["summary"], result)
        judge.assert_called_once()
        assert judge.call_args.args[1] == result["summary"]
        assert goals.load_goal(sid).turns_used == 1


@pytest.mark.asyncio
async def test_goal_judge_sees_only_parent_processes(hermes_home):
    from hermes_cli import goals
    from tools.process_registry import process_registry

    runner, _, entry, src = _make_runner_with_adapter()
    goals.GoalManager(entry.session_id).set("finish")
    parent = {"task_id": "shared", "owner_task_id": entry.session_id}
    child = dict(parent, owner_task_id="child")
    with patch.object(process_registry, "list_sessions", return_value=[child, parent]), patch.object(
        goals, "judge_goal", return_value=("done", "ok", False, None, False)
    ) as judge:
        await runner._post_turn_goal_continuation(session_entry=entry, source=src, final_response="ready")
    assert judge.call_args.kwargs["background_processes"] == [parent]


@pytest.fixture()
def workers(hermes_home, monkeypatch):
    """Dispatches are real; a test runs each worker body at the moment its work should finish."""
    from concurrent.futures import Future
    from queue import Queue

    from tools import async_delegation as ad
    from tools.process_registry import process_registry

    futures, bodies = [], []

    def submit(fn):
        futures.append(Future())
        bodies.append(lambda future=futures[-1]: future.set_result(fn()))
        return futures[-1]

    monkeypatch.setattr(ad, "_get_executor", lambda n: MagicMock(submit=submit))
    monkeypatch.setattr(ad, "_records", {})
    monkeypatch.setattr(process_registry, "completion_queue", Queue())
    yield bodies
    for future in futures:
        future.cancel()


def _dispatch_lane(session_id):
    from tools import async_delegation as ad

    handle = ad.dispatch_background_delegation(
        tool="delegate_backend_dev", result_kind=ad.RESULT_KIND_LANE, goal="build",
        runner=lambda: {"summary": "built"}, session_key="chat", parent_session_id=session_id)
    assert handle["status"] == "dispatched"
    return handle["delegation_id"]


def _auto_goal(label, session_id):
    return {"label": label, "confidence": 0.9, "message": "build it", "session_id": session_id,
            "contract_draft": {"outcome": "it is built"}}


@pytest.mark.asyncio
@pytest.mark.parametrize("start, finish", [
    ("task", "after"), ("task", "before"), ("task", "after restart"), ("task", "before restart"),
    ("task", "never"), ("approval", "after"), ("/goal", "after"), ("/goal once compressed", "after"),
])
async def test_goal_waits_for_work_dispatched_before_it_started(workers, monkeypatch, start, finish):
    """The dispatch happens first, so it cannot name the goal its own turn goes on to create."""
    from queue import Queue

    from hermes_cli import goals
    from hermes_cli.goal_command import dispatch_goal_command
    from tools import async_delegation as ad
    from tools.process_registry import process_registry
    from tools.process_registry_notifications import delegation_receipt

    runner, adapter, entry, src = _make_runner_with_adapter()
    sid = dispatcher = entry.session_id
    if start == "approval":
        goals.GoalManager(sid).set("build it")
        goals.GoalManager(sid).pause()
    if start == "/goal once compressed":
        db, dispatcher = goals._get_session_db(), f"before-{sid}"
        db.create_session(dispatcher, source="discord")
        db.end_session(dispatcher, "compression")
        db.create_session(sid, source="discord", parent_session_id=dispatcher)
    unit = _dispatch_lane(dispatcher)
    now = goals.time.time()
    monkeypatch.setattr(goals, "time", MagicMock(time=lambda: now))

    async def turn(text, *events, decision=None):
        await runner._post_turn_goal_continuation(
            session_entry=entry, source=src, final_response=text, auto_decision=decision,
            delegation_events=[delegation_receipt(event) for event in events])

    with patch.object(goals, "judge_goal", return_value=("continue", "more", False, None, False)) as judge:
        if "before" in finish:
            workers[0]()
        if start.startswith("/goal"):
            dispatch_goal_command(goals.GoalManager(sid), "build it", authorize_gate=lambda: None)
            await turn("dispatched")
        else:
            await turn("dispatched", decision=_auto_goal(start, sid))
        state = goals.load_goal(sid)
        assert state.status == "active" and state.turns_used == 0
        judge.assert_not_called()
        assert not adapter._pending_messages
        if finish == "never":
            now += goals._MAX_BARRIER_WAIT_S
            await turn("no result yet")
            judge.assert_called_once()
            return
        queue = process_registry.completion_queue
        if "restart" in finish:
            ad._records.clear()
            queue = Queue()
            monkeypatch.setattr("gateway.status._pid_exists", lambda pid: False)
            assert ad.restore_undelivered_completions(queue) == 1
            assert queue.queue[0]["goal_id"] == state.goal_id
        elif finish == "after":
            workers[0]()
        result = queue.get_nowait()
        assert result["delegation_id"] == unit
        await turn("integrated", result)
        await turn("replayed", result)
    judge.assert_called_once()
    assert judge.call_args.args[1] == "integrated"
    await _drain_until(lambda: adapter._pending_messages)
    assert adapter._pending_messages


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", ["another goal", "another session", "another home", "an earlier turn"])
async def test_new_goal_does_not_wait_for_work_that_is_not_its_own(workers, monkeypatch, tmp_path, owner):
    from hermes_cli import goals
    from tools import async_delegation as ad

    runner, _, entry, src = _make_runner_with_adapter()
    previous = goals.GoalManager(entry.session_id)
    if owner == "another goal":
        previous.set("previous goal")
    with monkeypatch.context() as patched:
        if owner == "another home":
            patched.setenv("HERMES_HOME", str(tmp_path / "other"))
        unit = _dispatch_lane("other" if owner == "another session" else entry.session_id)
    if owner == "an earlier turn":
        workers[0]()
        assert ad.mark_completion_delivered(unit)
    previous.clear()
    tag = ad._records[unit]["goal_id"]
    with patch.object(goals, "judge_goal", return_value=("done", "ok", False, None, False)) as judge:
        await runner._post_turn_goal_continuation(
            session_entry=entry, source=src, final_response="answered",
            auto_decision=_auto_goal("task", entry.session_id))
    judge.assert_called_once()
    assert ad._records[unit]["goal_id"] == tag


@pytest.mark.parametrize("resumed", ["before", "during", "after"])
@pytest.mark.parametrize("wait", ["returned", "taken over", "abandoned", "abandoned once finished"])
def test_foreground_wait_holds_its_goal_only_if_abandoned(workers, resumed, wait):
    from hermes_cli import goals
    from tools import async_delegation as ad
    from tools.process_registry import process_registry
    from tools.process_registry_notifications import delegation_receipt

    def reached(moment):
        if moment == resumed:
            goals.GoalManager("s").resume()

    def turn(text, *events):
        goals.GoalManager("s").evaluate_after_turn(text, delegation_events=[delegation_receipt(e) for e in events])

    goals.GoalManager("s").set("build it")
    goals.GoalManager("s").pause()
    reached("before")
    ad.register_inline_wait("unit", parent_session_id="s")
    reached("during")
    event = {"type": "async_delegation", "delegation_id": "unit", "status": "completed"}
    if wait == "taken over":
        ad.drop_inline_wait("unit")
        assert ad.claim_inline_takeover("unit")
    elif wait == "abandoned":
        ad.abandon_inline_wait("unit")
    else:
        ad.publish_terminal_event(event, {})
        if wait == "returned":
            assert ad.claim_inline_result("unit") and ad.finalize_inline_delivery("unit", "completed")
            ad.finalize_external_delegation("unit", "completed")
        else:
            assert ad.publish_terminal_event(ad.abandon_inline_wait("unit"), {})
    reached("after")
    with patch.object(goals, "judge_goal", return_value=("continue", "more", False, None, False)) as judge:
        turn("waited")
        if "abandoned" in wait:
            judge.assert_not_called()
            if wait == "abandoned":
                assert ad.publish_terminal_event(event, {})
            result = process_registry.completion_queue.get_nowait()
            turn("integrated", result)
            turn("replayed", result)
    judge.assert_called_once()
    assert judge.call_args.args[1] == ("integrated" if "abandoned" in wait else "waited")


@pytest.mark.parametrize("ending", ["finished", "abandoned"])
def test_replayed_result_names_the_goal_that_took_the_work(workers, monkeypatch, ending):
    """The goal takes the work while its outcome is being stored."""
    import threading
    from contextlib import nullcontext
    from queue import Queue

    from hermes_cli import goals
    from tools import async_delegation as ad, workstart_bridge

    unit, manager = _dispatch_lane("s"), goals.GoalManager("s")
    monkeypatch.setattr(workstart_bridge, "_invoke", lambda *args: None)
    if ending == "finished":
        store = ad._persist_completion
        monkeypatch.setattr(ad, "_persist_completion", lambda *args: (manager.set("x"), store(*args)))
        workers[0]()
    else:
        # The goal is in another process, which only the database lock can hold back.
        monkeypatch.setattr(ad, "_DB_LOCK", nullcontext())
        other = threading.Thread(target=manager.set, args=("x",))
        with patch.object(ad, "_owner_alive", lambda *args: other.start() or other.join(1)):
            assert ad.recover_abandoned_delegations() == 1
        other.join()
    assert manager.state.adopted_delegations == [unit]
    ad._records.clear()
    replayed = Queue()
    monkeypatch.setattr("gateway.status._pid_exists", lambda pid: False)
    assert ad.restore_undelivered_completions(replayed) == 1
    assert replayed.get_nowait()["goal_id"] == manager.state.goal_id


def test_work_taken_while_its_log_is_recorded_keeps_its_goal(workers, monkeypatch):
    import threading
    from contextlib import nullcontext

    from hermes_cli import goals
    from tools import async_delegation as ad, workstart_bridge

    unit, manager = _dispatch_lane("s"), goals.GoalManager("s")
    monkeypatch.setattr(workstart_bridge, "_invoke", lambda *args: None)
    # The goal is in another process, which only the database lock can hold back.
    monkeypatch.setattr(ad, "_DB_LOCK", nullcontext())
    other = threading.Thread(target=manager.set, args=("x",))
    with patch.object(ad, "time", MagicMock(time=lambda: other.start() or other.join(1) or 1.0)):
        ad.record_spawn_log_path(unit, "run.jsonl")
    other.join()
    assert manager.state.adopted_delegations == [unit]
    with ad._transaction() as conn:
        assert conn.execute("""SELECT json_extract(task_json, '$.goal_id'), json_extract(task_json, '$.log_path')
                               FROM async_delegations""").fetchall() == [(manager.state.goal_id, "run.jsonl")]


def test_goal_does_not_adopt_work_of_a_session_continuing_its_own(workers):
    from hermes_cli import goals

    db = goals._get_session_db()
    db.create_session("old", source="discord")
    db.end_session("old", "compression")
    db.create_session("new", source="discord", parent_session_id="old")
    before, after = _dispatch_lane("old"), _dispatch_lane("new")
    assert goals.GoalManager("old").set("x").adopted_delegations == [before]
    assert goals.GoalManager("new").set("x").adopted_delegations == [after]


def test_goals_adopting_at_once_do_not_share_work(workers):
    from hermes_cli import goals
    from tools import async_delegation as ad, async_delegation_goals as adg

    unit = _dispatch_lane("s")
    decide, winner = adg.goal_adopt, goals.GoalManager("s")

    def outrun(*args):
        with patch.object(adg, "goal_adopt", decide):
            winner.set("winner")
        return decide(*args)

    loser = goals.GoalManager("s")
    with patch.object(adg, "goal_adopt", outrun):
        loser.set("loser")
    assert (winner.state.adopted_delegations, loser.state.adopted_delegations) == ([unit], [])
    assert ad._records[unit]["goal_id"] == winner.state.goal_id
    with ad._transaction() as conn:
        assert conn.execute("SELECT json_extract(task_json, '$.goal_id') FROM async_delegations").fetchall() == [
            (winner.state.goal_id,)]

