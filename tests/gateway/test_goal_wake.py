"""A parked /goal resumes in its gateway chat once its wait ends, without a user message."""
import asyncio
import os
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent.secret_scope import set_multiplex_active
from gateway import run_goals, status
from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.overlap_registry import OverlapSuccessorRegistry
from gateway.platforms.event import MessageEvent, ProcessingOutcome, settle_replay_completion
from gateway.run import GatewayRunner, _profile_runtime_scope
from gateway.session import SessionSource
from hermes_cli import goals
from hermes_constants import get_hermes_home
from plugins.platforms.discord.adapter import DiscordAdapter
from plugins.platforms.discord.hub import default_socket_path
from tools import async_delegation, process_registry


def thread_source(chat="77", profile=None):
    return SessionSource(platform=Platform.DISCORD, chat_type="thread", chat_id=chat, thread_id=chat,
                         user_id="42", profile=profile)


class Gateway:
    """A real runner, session store and Discord adapter. Only the agent run is replaced, by its launch."""

    def __init__(self, config=None):
        self.runner, self.adapters = GatewayRunner(config or GatewayConfig()), []
        self.runner.adapters = {Platform.DISCORD: self.adapter()}
        self.turns, self.outcome, self.may_launch = [], ProcessingOutcome.SUCCESS, asyncio.Event()
        self.may_launch.set()

    def adapter(self):
        self.adapters.append(DiscordAdapter(PlatformConfig(enabled=True, typing_indicator=False)))
        self.adapters[-1].set_message_handler(self.launch)
        return self.adapters[-1]

    async def launch(self, event):
        await self.may_launch.wait()
        if settle_replay_completion(event, self.outcome) and self.outcome is ProcessingOutcome.SUCCESS:
            self.turns.append((event.text, event.source.chat_id, event.source.thread_id, get_hermes_home()))

    def goal(self, text="ship it", source=None):
        manager = goals.GoalManager(self.runner.session_store.get_or_create_session(source or thread_source()).session_id)
        manager.set(text)
        return manager

    async def drain(self):
        self.may_launch.set()
        for adapter in self.adapters:
            while adapter._background_tasks:
                await asyncio.gather(*adapter._background_tasks)

    async def tick(self, drain=True):
        """One pass of the gateway's own periodic loop."""
        keep_running = iter([True, False])

        async def sleep(_delay):
            self.runner._running = next(keep_running)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(run_goals, "asyncio", SimpleNamespace(**{**vars(asyncio), "sleep": sleep}))
            await self.runner._loop_wakeup_watcher()
        if drain:
            await self.drain()

    async def offer(self):
        """A pass whose turn is on its way but has not launched yet."""
        self.may_launch.clear()
        await self.tick(drain=False)
        assert self.adapters[0]._active_sessions


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    clock, real_time = SimpleNamespace(ahead=0.0), time.time
    monkeypatch.setattr(time, "time", lambda: real_time() + clock.ahead)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(process_registry, "process_registry", process_registry.ProcessRegistry())
    monkeypatch.setattr(async_delegation, "_records", {})
    goals._DB_CACHE.clear()
    goals._get_session_db()
    yield clock
    goals._DB_CACHE.clear()


def park(manager, kind, clock, notify=False):
    """Park on a real barrier and return the step that ends it."""
    if kind == "timer":
        manager.wait_for_seconds(1800)
        return lambda: setattr(clock, "ahead", 1801)
    registry, child = process_registry.process_registry, subprocess.Popen(["sleep", "60"])
    process = process_registry.ProcessSession(
        id="proc_ci", command="ci", pid=child.pid, started_at=1.0, notify_on_complete=notify)
    registry._running[process.id] = process
    manager.wait_on(child.pid) if kind == "pid" else manager.wait_on_session(process.id)

    def end():
        child.kill()
        child.wait()
        process.exited = True
        registry._finished[process.id] = registry._running.pop(process.id)
    return end


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["timer", "pid", "session"])
async def test_ended_wait_starts_exactly_one_turn_in_its_thread(env, kind):
    gateway = Gateway()
    manager = gateway.goal()
    end = park(manager, kind, env)
    await gateway.tick()
    assert gateway.turns == []
    end()
    await gateway.tick()
    await gateway.tick()
    [(text, chat, thread, _home)] = gateway.turns
    assert "ship it" in text and (chat, thread) == ("77", "77")
    state = goals.load_goal(manager.session_id)
    assert state.status == "active" and not state.parked()


RESULT_IS_OVER = {
    "delivered": lambda gateway: gateway.runner._mark_completions_delivered_locked([("completion", "proc_ci", 1.0)]),
    "read": lambda _gateway: process_registry.process_registry._completion_consumed.add("proc_ci"),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("over", RESULT_IS_OVER)
@pytest.mark.parametrize("kind", ["pid", "session"])
async def test_process_whose_result_starts_a_turn_gets_no_second_one(env, kind, over):
    gateway = Gateway()
    park(gateway.goal(), kind, env, notify=True)()
    await gateway.tick()
    assert gateway.turns == []
    RESULT_IS_OVER[over](gateway)
    await gateway.tick()
    assert len(gateway.turns) == 1


@pytest.mark.asyncio
async def test_result_queued_for_the_chat_goes_first(env):
    gateway = Gateway()
    park(gateway.goal(), "timer", env)()
    queue = process_registry.process_registry.completion_queue
    queue.put({"session_key": gateway.runner.session_store.get_or_create_session(thread_source()).session_key})
    await gateway.tick()
    assert gateway.turns == []
    queue.get_nowait()
    await gateway.tick()
    assert len(gateway.turns) == 1


CHANGES = {
    "cleared": lambda m: m.clear(),
    "paused": lambda m: m.pause(),
    "done": lambda m: m.mark_done("shipped"),
    "replaced": lambda m: m.set("another goal"),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("offered", [False, True])
@pytest.mark.parametrize("change", CHANGES)
async def test_goal_that_changed_is_not_resumed(env, change, offered):
    gateway = Gateway()
    manager = gateway.goal()
    park(manager, "timer", env)()
    if offered:
        await gateway.offer()
    CHANGES[change](goals.GoalManager(manager.session_id))
    before = goals.load_goal(manager.session_id)
    await gateway.drain()
    await gateway.tick()
    assert gateway.turns == [] and goals.load_goal(manager.session_id) == before


@pytest.mark.asyncio
async def test_busy_chat_is_resumed_once_it_is_idle(env):
    gateway = Gateway()
    park(gateway.goal(), "timer", env)()
    gateway.may_launch.clear()
    await gateway.adapters[0].handle_message(MessageEvent(text="hi", source=thread_source()))
    await gateway.tick(drain=False)
    await gateway.drain()
    assert [text for text, *_ in gateway.turns] == ["hi"]
    await gateway.tick()
    assert len(gateway.turns) == 2 and "ship it" in gateway.turns[1][0]


@pytest.mark.asyncio
async def test_wait_that_ended_during_downtime_is_resumed_by_one_of_two_gateways(env):
    stopping = Gateway()
    park(stopping.goal(), "timer", env)()
    stopping.runner._draining = True
    await stopping.tick()
    assert stopping.turns == []
    gateways = [Gateway(), Gateway()]
    for gateway in gateways:
        await gateway.offer()
    for gateway in gateways:
        await gateway.drain()
    assert sorted(len(gateway.turns) for gateway in gateways) == [0, 1]


@pytest.mark.asyncio
async def test_refused_turn_keeps_the_wait_and_is_offered_again_later(env):
    gateway = Gateway()
    manager = gateway.goal()
    park(manager, "timer", env)()
    gateway.outcome = ProcessingOutcome.DEFERRED
    await gateway.tick()
    assert goals.load_goal(manager.session_id) == manager.state
    gateway.outcome = ProcessingOutcome.SUCCESS
    env.ahead += 60
    await gateway.tick()
    assert len(gateway.turns) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("runs, turns", [("older", 0), ("newer", 0), ("of another home", 1)])
async def test_goal_waits_for_a_process_that_another_gateway_may_own(env, monkeypatch, tmp_path, runs, turns):
    """In a restart the older gateway keeps its background processes, which the newer one does not know."""
    other, me = subprocess.Popen(["sleep", "60"]), os.getpid()
    monkeypatch.setattr(status, "_looks_like_gateway_process", lambda pid: pid == other.pid and other.poll() is None)
    successor, home, predecessor = {"older": (me, tmp_path, other.pid), "newer": (other.pid, tmp_path, me),
                                    "of another home": (other.pid, tmp_path / "other", 1)}[runs]
    hub_file = default_socket_path().parent / "hub-overlap-successors.json"
    OverlapSuccessorRegistry(state_path=hub_file).record_spawn(successor, str(home), predecessor)
    gateway = Gateway()
    gateway.goal().wait_on_session("proc_of_the_other")
    await gateway.tick()
    assert len(gateway.turns) == turns
    other.kill()
    other.wait()
    await gateway.tick()
    assert len(gateway.turns) == 1


@pytest.mark.asyncio
async def test_live_worker_takes_over_a_wait_that_ended(env):
    gateway = Gateway()
    manager = gateway.goal()
    async_delegation.register_background_delegation(delegation_id="worker", parent_session_id=manager.session_id)
    park(manager, "timer", env)()
    await gateway.tick()
    held = goals.load_goal(manager.session_id)
    assert gateway.turns == [] and held.delegation_hold and "worker" in held.delegation_deadlines
    env.ahead += goals._MAX_BARRIER_WAIT_S + 60
    await gateway.tick()
    assert len(gateway.turns) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("recorded", [True, False], ids=["automatic", "stored before goals had an origin"])
async def test_automatic_goal_is_not_woken_when_its_worker_goes_silent(env, recorded):
    """A wake would be a forced turn outside the one its delivery check may grant."""
    gateway = Gateway()
    manager = gateway.goal()
    manager.set("ship it", origin="automatic")
    async_delegation.register_background_delegation(delegation_id="worker", parent_session_id=manager.session_id)
    manager.evaluate_after_turn("The worker has started.")
    if not recorded:
        manager.state.origin = ""
        goals.save_goal(manager.session_id, manager.state)
    held = goals.load_goal(manager.session_id)
    assert held.delegation_hold and held.is_automatic
    env.ahead += goals._MAX_BARRIER_WAIT_S + 60
    await gateway.tick()
    assert gateway.turns == [] and goals.load_goal(manager.session_id) == held


@pytest.mark.asyncio
async def test_each_goal_resumes_under_its_own_profile_and_bot(env, tmp_path, monkeypatch):
    homes = {"default": tmp_path, "alpha": tmp_path / "profiles" / "alpha"}
    homes["alpha"].mkdir(parents=True)
    (tmp_path / "config.yaml").write_text("gateway:\n  multiplex_profiles: true\n")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr("hermes_constants.get_default_hermes_root", lambda: tmp_path)
    set_multiplex_active(True)
    try:
        gateway = Gateway(GatewayConfig(multiplex_profiles=True))
        gateway.runner._primary_profile_name = "default"
        gateway.runner._profile_adapters = {"alpha": {Platform.DISCORD: gateway.adapter()}}
        for name, home in homes.items():
            with _profile_runtime_scope(home):
                source = thread_source(name, None if name == "default" else name)
                gateway.goal(f"goal of {name}", source).wait_for_seconds(1800)
        env.ahead = 1801
        await gateway.tick()
        await gateway.tick()
        resumed = {chat: (f"goal of {chat}" in text, home) for text, chat, _thread, home in gateway.turns}
        assert len(gateway.turns) == 2 and resumed == {name: (True, home) for name, home in homes.items()}
    finally:
        set_multiplex_active(False)
