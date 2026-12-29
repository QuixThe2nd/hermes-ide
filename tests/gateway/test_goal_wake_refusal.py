"""A refused wake never reaches the agent, and whatever else waits in its chat still gets a turn."""
import asyncio
import threading
from itertools import product
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway import goal_wake
from gateway.config import PlatformConfig
from gateway.platforms.base import SendResult
from gateway.platforms.event import MessageEvent
from hermes_cli import goals
from plugins.platforms.discord.hub_client import DiscordHubClientAdapter
from plugins.platforms.matrix.hub_client import MatrixHubClientAdapter
from tests.gateway.test_completion_admission import pending
from tests.gateway.test_goal_wake import Gateway, env, park, thread_source  # noqa: F401
from tests.gateway.test_overlap_handoff_outcome import SOURCE, world  # noqa: F401
from tests.gateway.test_proxy_mode import _FakeSession, _FakeSSEResponse
from tests.gateway.test_queued_followup_processing_hooks import _install_fake_agent
from tests.gateway.test_restart_background_accounting import _watch
from tools import process_registry
from tools.async_delegation import get_durable_delegation

ARRIVALS = [("user",), ("result",), ("user", "result"), ("result", "user")]


class Agent:
    """Like the real one, it ends a turn at once that starts with an interrupt pending."""
    tools, _interrupt_message = [], None

    def __init__(self, **_kwargs):
        self.clear_interrupt = self.interrupt

    def interrupt(self, message=None, **_kwargs):
        self._interrupt_message = message

    def run_conversation(self, message, **_kwargs):
        if not self._interrupt_message:
            self.chat.receives(message)
            self.chat.gate.wait(20)
        text, self._interrupt_message = self._interrupt_message, None
        return {"final_response": "ok", "messages": [], "api_calls": 1, "interrupted": bool(text), "interrupt_message": text}


class Chat(Gateway):
    """The gateway's own path from its adapter to the agent, and a goal in the chat whose wait is over."""

    def __init__(self, clock):
        super().__init__()
        self.clock, self.gate, self.started, self.bot = clock, threading.Event(), asyncio.Event(), self.adapters[0]
        self.bot.set_message_handler(self.runner._handle_message)
        self.bot.set_busy_session_handler(self.runner._handle_active_session_busy_message)
        self.bot.on_processing_start = lambda _event: self.started.wait()
        self.bot.send = AsyncMock(return_value=SendResult(success=True, message_id="9"))
        self.runner._is_user_authorized, self.runner._run_post_turn_hooks = lambda _source: True, AsyncMock()
        self.key = self.runner.session_store.get_or_create_session(thread_source()).session_key
        self.manager = self.goal()
        park(self.manager, "timer", clock)()

    def receives(self, text):
        self.turns.append("wake" if "ship it" in text else "result" if "ASYNC DELEGATION" in text else text)

    async def arrive(self, kind):
        event = MessageEvent(text=kind, source=thread_source(), message_id="2")
        if kind == "result":
            assert await self.runner._deliver_async_delegation_group([pending(self.key, "result")])
        else:  # a live turn whose adapter was replaced by a reconnect hears of a message from the runner
            await (self.bot.handle_message if kind == "user" else self.runner._handle_message)(event)

    async def until(self, condition):
        async with asyncio.timeout(20):
            while not condition():
                await asyncio.sleep(0.01)

    async def finish(self):
        self.started.set()
        self.gate.set()
        await self.until(lambda: not (self.bot._active_sessions or self.runner._running_agents))

    def parked(self):
        return goals.load_goal(self.manager.session_id) == self.manager.state


@pytest.fixture
def chat(env, monkeypatch, tmp_path):  # noqa: F811
    _install_fake_agent(monkeypatch, tmp_path, Agent)
    monkeypatch.setattr("hermes_cli.goal_intent.evaluate_goal_intent", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(Agent, "chat", chat := Chat(env), raising=False)
    yield chat
    chat.gate.set()


@pytest.fixture
def proxy(chat, monkeypatch):
    class Remote(_FakeSession):
        def post(self, _url, json, **_kwargs):
            chat.receives(json["messages"][-1]["content"])
            return _FakeSSEResponse(self.status, ['data: {"choices": [{"delta": {"content": "ok"}}]}\n', "data: [DONE]\n"],
                                    error_text='{"error":{"code":"gateway_draining"}}' if self.status == 503 else "")

    monkeypatch.setenv("GATEWAY_PROXY_URL", "http://proxy.invalid")
    monkeypatch.setattr("aiohttp.ClientSession", lambda **_kwargs: Remote(None))
    Remote.status = 200
    return Remote


@pytest.mark.asyncio
@pytest.mark.parametrize("refused", [False, True])
@pytest.mark.parametrize("runs, arrivals", [
    ("agent", ("user after a reconnect",)), *product(["agent", "proxy"], [(), *ARRIVALS])])
async def test_what_arrives_while_a_wake_launches_gets_its_turn(chat, monkeypatch, request, runs, arrivals, refused):
    if runs == "proxy":
        request.getfixturevalue("proxy")
        await chat.tick(drain=False)
    else:  # until the last moment before the agent gets the text
        chat.started.set()
        replace = goal_wake.replace_goal
        monkeypatch.setattr(goal_wake, "replace_goal", lambda *args: chat.gate.wait(20) and replace(*args))
        await chat.tick(drain=False)
        await chat.until(lambda: isinstance(chat.runner._running_agents.get(chat.key), Agent))
    for kind in arrivals:
        await chat.arrive(kind)
    if refused:
        goals.GoalManager(chat.manager.session_id).clear()
    chat.bot.send.reset_mock()  # the notice that a message waits
    await chat.finish()
    interrupted = runs == "agent" and {*arrivals} - {"result"}
    assert sorted(chat.turns) == sorted([*["wake"] * (not refused and not interrupted), *arrivals])
    assert chat.bot.send.await_count == len(chat.turns)


@pytest.mark.asyncio
@pytest.mark.parametrize("refused", [False, True])
@pytest.mark.parametrize("busy", ["adapter", "runner"])
@pytest.mark.parametrize("arrivals", ARRIVALS, ids="+".join)
async def test_chat_that_gets_busy_first_is_offered_the_wake_again(chat, monkeypatch, arrivals, busy, refused):
    async def first_arrives(*_args):
        await chat.arrive(arrivals[0])
        await chat.until(lambda: chat.turns)
        if busy == "runner":  # a reconnect replaced the adapter under the live turn
            chat.bot._active_sessions.clear()

    async def runner_has_answered():  # to a later message it answers only while the turn is live
        if busy == "runner":
            await chat.until(lambda: not chat.bot._active_sessions)

    chat.started.set()
    with monkeypatch.context() as patch:
        patch.setattr(chat.runner.async_session_store, "get_session_metadata", first_arrives)
        await chat.tick(drain=False)
    await runner_has_answered()
    assert chat.parked() and not chat.runner._queue_depth(chat.key, adapter=chat.bot)
    for kind in arrivals[1:]:
        await chat.arrive(kind)
        if kind == "user":
            await runner_has_answered()
    if refused:
        chat.manager.clear()
    await chat.finish()
    assert chat.turns == [*arrivals]
    chat.clock.ahead += 60
    await chat.tick(drain=False)
    await chat.finish()
    assert chat.turns == [*arrivals, *["wake"] * (not refused)]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["wake", "result"])
async def test_what_the_proxy_does_not_accept_is_offered_again(chat, proxy, kind):
    if kind == "result":
        process_registry.process_registry.completion_queue.put(pending(chat.key, "result"))
    for proxy.status, asked, replies in [(503, 1, 0), (200, 2, 1)]:
        if kind == "wake":
            await chat.tick(drain=False)
        chat.started.set()
        await _watch(chat.runner, until=lambda asked=asked: len(chat.turns) == asked)
        await chat.finish()
        assert (chat.turns, chat.bot.send.await_count) == ([kind] * asked, replies)
        assert chat.parked() == (kind == "result" or not replies)
        chat.clock.ahead += 60


@pytest.mark.asyncio
async def test_result_queued_behind_rejected_proxy_wake_retries_independently(chat, proxy):
    proxy.status = 503
    await chat.tick(drain=False)
    await chat.arrive("result")
    await chat.finish()
    assert chat.turns == ["wake", "result"]
    assert chat.parked()
    assert get_durable_delegation("result")["delivery_state"] == "pending"

    proxy.status = 200
    await _watch(chat.runner, until=lambda: len(chat.turns) == 3)
    await chat.finish()
    await _watch(chat.runner)
    assert chat.turns == ["wake", "result", "result"]
    assert get_durable_delegation("result")["delivery_state"] == "delivered"
    assert chat.bot.send.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["before-headers", "after-headers", "unmarked-503"])
async def test_unconfirmed_proxy_wake_is_not_replayed(chat, proxy, monkeypatch, failure):
    from aiohttp import ServerDisconnectedError

    class Disconnect(_FakeSSEResponse):
        async def __aenter__(self):
            if failure == "before-headers":
                raise ServerDisconnectedError()
            return self

        async def iter_any(self):
            raise ServerDisconnectedError()
            yield  # aiohttp's body iterator is an async generator

    def post(_self, _url, json, **_kwargs):
        chat.receives(json["messages"][-1]["content"])
        return Disconnect(503 if failure == "unmarked-503" else 200)

    monkeypatch.setattr(proxy, "post", post)
    await chat.tick(drain=False)
    await chat.finish()
    assert not chat.parked()
    chat.bot.send.assert_not_awaited()
    chat.clock.ahead += 60
    await chat.tick(drain=False)
    await chat.finish()
    assert chat.turns == ["wake"]

@pytest.mark.asyncio
@pytest.mark.parametrize("client", [DiscordHubClientAdapter, MatrixHubClientAdapter])
async def test_wake_for_a_chat_of_the_next_gateway_is_not_sent_there(client):
    adapter, event = client(PlatformConfig(token="fake")), MessageEvent(text="wake", source=SOURCE, internal=True)
    adapter.gateway_runner = SimpleNamespace(_draining=True)
    adapter._call = AsyncMock(return_value={"owner": "next", "version": 1})
    event._gateway_turn_plan = {"local_only": True}
    await adapter.handle_message(event)
    assert not event._gateway_accepted and [call.args[0] for call in adapter._call.await_args_list] == ["register"]
    assert set(adapter._call.await_args.args[1]) == {"session_key"}


@pytest.mark.asyncio
@pytest.mark.parametrize("cleared", [False, True])
async def test_wake_that_meets_a_restart_is_left_to_the_next_gateway(env, world, cleared):  # noqa: F811
    """Passed on as a message, it would run whatever became of the goal meanwhile."""
    old = world.generation("old").attach()
    manager = goals.GoalManager(old.runner.session_store.get_or_create_session(SOURCE).session_id)
    manager.set("ship it")
    park(manager, "timer", env)()
    await goal_wake.wake_ended_goals(old.runner, None)
    assert old.adapter._active_sessions
    old.drain()
    new = world.generation("new").attach()
    old.adapter.mark_overlap_successor_ready()
    if cleared:
        manager.clear()
    await old.settle()
    await new.settle()
    assert world.turns == []
    await goal_wake.wake_ended_goals(new.runner, None)
    await new.settle()
    assert [turn.by for turn in world.turns] == ["new"] * (not cleared)
