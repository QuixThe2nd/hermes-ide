"""The recall-start line is the first row of the turn's progress box.

Regression: sent straight to the adapter, it was a plain message above the box.
"""

import asyncio
from types import SimpleNamespace
from typing import Any, cast

import pytest

from gateway.context_injection_labels import CONTEXT_INJECTION_RECALL_START_LABEL as RECALL
from gateway.run_turn_runner import TurnRunner
from tests.gateway.test_progress_codebox_lanes import FakeAdapter, StubRunner, _progress_context

pytestmark = pytest.mark.asyncio


def _turn(**overrides):
    adapter, ctx = FakeAdapter(), _progress_context(grouping="accumulate")
    ctx._status_adapter, ctx._status_chat_id = adapter, "c1"
    ctx._loop_for_step = asyncio.get_running_loop()
    ctx.user_config = {"display": {"context_injection_content": False}}
    vars(ctx).update(overrides)
    return TurnRunner(cast(Any, StubRunner(adapter)), ctx), ctx, adapter


async def _until(condition):
    async with asyncio.timeout(10):
        while not condition():
            await asyncio.sleep(0.02)


async def test_recall_row_opens_the_box_the_injection_rows_join():
    runner, _, adapter = _turn()
    consumer = asyncio.create_task(runner.send_progress_messages())
    try:
        runner._status_callback_sync("lifecycle", RECALL)
        await _until(lambda: adapter.sent)  # on screen before the lookup returns
        runner.progress_callback("context.injected", args={"content": "a note", "kinds": ["saved_notes"]})
        await _until(lambda: adapter.edited or len(adapter.sent) > 1)
    finally:
        consumer.cancel()
        await asyncio.gather(consumer, return_exceptions=True)
    assert adapter.sent == [f"```\n{RECALL}\n```"]
    assert adapter.edited[-1] == ("m1", f"```\n{RECALL}\n📌 Injecting saved notes\n```")


async def test_recall_row_ends_a_run_of_repeated_tool_rows():
    runner, ctx, _ = _turn()
    runner.progress_callback("tool.started", "web_search", "same query", {})
    runner._status_callback_sync("lifecycle", RECALL)
    runner.progress_callback("tool.started", "web_search", "same query", {})
    before, recall, after = ctx.progress_queue.queue
    assert (recall, after) == (RECALL, before)


async def test_stopped_run_gets_no_recall_row():
    runner, ctx, adapter = _turn(agent_holder=[SimpleNamespace(is_interrupted=True)])
    runner._status_callback_sync("lifecycle", RECALL)
    await asyncio.sleep(0.1)
    assert ctx.progress_queue.empty() and adapter.sent == []


@pytest.mark.parametrize("line,overrides", [
    (RECALL, {"tool_progress_enabled": False}),
    (RECALL, {"progress_queue": None}),
    (RECALL, {"_native_slack_task_cards": True}),
    ("⏳ Compressing context", {}),
])
async def test_direct_status_route_is_kept(line, overrides):
    """No usable text queue, or any other lifecycle line: one plain send."""
    runner, ctx, adapter = _turn(**overrides)
    runner._status_callback_sync("lifecycle", line)
    await _until(lambda: adapter.sent)
    assert adapter.sent == [line]
    assert ctx.progress_queue is None or ctx.progress_queue.empty()
