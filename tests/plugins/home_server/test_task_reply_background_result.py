"""A background result that arrives while its session is answering a reply in a task's thread.

The result belongs to the session's own chat and the running turn to the thread, so neither may
take the other's place, also when the gateway stops before the result got a turn.
"""

import asyncio
import queue

import pytest

from gateway.completion_settlement import take_back_completions
from tests.plugins.home_server.test_task_replies import DM, gateway  # noqa: F401
from tests.plugins.home_server.test_tasks import discord_server, go_binary, tasks  # noqa: F401
from tools import async_delegation
from tools.process_registry import process_registry


@pytest.fixture
def results(monkeypatch):
    """The queue finished delegations arrive in, with a clean delegation registry behind it."""
    monkeypatch.setattr(process_registry, "completion_queue", queue.Queue())
    async_delegation._reset_for_tests()
    yield process_registry.completion_queue
    async_delegation._reset_for_tests()


async def _deliver_next(gateway, results):  # noqa: F811
    event = await asyncio.to_thread(results.get, timeout=20)
    assert await gateway.runner._deliver_async_delegation_group([event]) is True


async def _take_back(gateway, results):  # noqa: F811
    """What the watcher does for a result that is on its row again."""
    async with asyncio.timeout(20):
        while results.empty():
            await take_back_completions(gateway.runner, set())
            await asyncio.sleep(0.1)
    await _deliver_next(gateway, results)
    await gateway.settle()


@pytest.mark.asyncio
@pytest.mark.parametrize("stopping", [False, True])
async def test_a_result_that_arrives_during_a_reply_reaches_its_own_chat_once(gateway, results, stopping):  # noqa: F811
    task, origin = await gateway.task()
    await gateway.busy("msg-running", chat=task["thread_id"])
    async_delegation.dispatch_async_delegation(
        delegation_id="deleg_a", goal="bake", context=None, toolsets=None, role="leaf", model=None,
        session_key=origin.session_key, runner=lambda: {"status": "completed", "summary": "msg-result"})
    await _deliver_next(gateway, results)
    gateway.runner._draining = stopping
    await gateway.free()
    assert gateway.answers("msg-running") == [task["thread_id"]]

    if stopping:
        assert gateway.model.about("msg-result") == []
        gateway = gateway.start()
        await _take_back(gateway, results)

    assert len(gateway.model.about("msg-result")) == 1
    assert gateway.answers("msg-result") == [DM]
    assert async_delegation.get_durable_delegation("deleg_a")["delivery_state"] == "delivered"


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["/stop", "/new"])
@pytest.mark.parametrize("turn_ends_first", [False, True])
async def test_a_command_keeps_waiting_results(gateway, results, command, turn_ends_first):  # noqa: F811
    _, origin = await gateway.task()
    await gateway.busy("msg-running")
    for name in ("one", "two"):
        async_delegation.dispatch_async_delegation(
            delegation_id=f"deleg_{name}", goal="bake", context=None, toolsets=None, role="leaf", model=None,
            session_key=origin.session_key, runner=lambda name=name: {"status": "completed", "summary": f"msg-{name}"})
        await _deliver_next(gateway, results)
    if turn_ends_first:
        gateway.replies_wait_for_the_turn(origin)
    await gateway.say(command, wait=False)
    await gateway.free()
    if command == "/new":  # the queue ends with the conversation, which gives the second one back
        assert async_delegation.get_durable_delegation("deleg_two")["delivery_state"] == "pending"
        await _take_back(gateway, results)
    for name in ("one", "two"):
        assert len(gateway.model.about(f"msg-{name}")) == 1
        assert gateway.answers(f"msg-{name}") == [DM]
        assert async_delegation.get_durable_delegation(f"deleg_{name}")["delivery_state"] == "delivered"
