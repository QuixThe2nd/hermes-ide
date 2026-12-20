"""Gateway routing of ``llm.calling`` progress events.

The agent queues one event per real model API call; the gateway renders it
as a row on the SAME progress card as the tool-progress and
context-injection lines (one fenced code box, accumulated and edited in
place — never a separate message per call), gated by
``display.tool_progress`` like every other progress row.
"""

import asyncio
import importlib

import pytest

from tests.gateway.test_progress_codebox_lanes import (
    FakeAdapter,
    StubRunner,
    _progress_context,
)

FIRST = {"model": "gpt-5.2", "attempt": 1}
RETRY = {"model": "gpt-5.2", "attempt": 2}


def _runner(ctx):
    cls = importlib.import_module("gateway.run_turn_runner").TurnRunner
    return cls(StubRunner(FakeAdapter()), ctx)


def test_rows_carry_the_model_and_number_retries():
    ctx = _progress_context()
    runner = _runner(ctx)

    runner.progress_callback("llm.calling", "llm", None, FIRST)
    runner.progress_callback("llm.calling", "llm", None, RETRY)

    assert [ctx.progress_queue.get_nowait() for _ in range(2)] == [
        "📤 Sending to LLM provider (gpt-5.2)",
        "📤 Sending to LLM provider (gpt-5.2, retry 2)",
    ]
    assert ctx.progress_queue.empty()


def test_tool_progress_off_suppresses_the_line():
    ctx = _progress_context()
    ctx.tool_progress_enabled = False

    _runner(ctx).progress_callback("llm.calling", "llm", None, FIRST)

    assert ctx.progress_queue.empty()


def test_junk_args_never_render():
    ctx = _progress_context()
    runner = _runner(ctx)

    runner.progress_callback("llm.calling", "llm", None, None)

    assert ctx.progress_queue.get_nowait() == "📤 Sending to LLM provider"


def test_junk_args_never_render():
    """A non-dict payload is a broken caller: drop it, same as the
    context-injection branch, rather than render a guessed row."""
    ctx = _progress_context()
    _runner(ctx).progress_callback("llm.calling", "llm", None, None)
    assert ctx.progress_queue.empty()


@pytest.mark.asyncio
async def test_rows_join_the_accumulated_fenced_card():
    """Same card as the injection lines: one box, edited in place."""
    ctx = _progress_context(grouping="accumulate")
    runner = _runner(ctx)
    adapter = runner._runner._adapter
    runner.progress_callback("llm.calling", "llm", None, FIRST)
    # An injection heading row, staged exactly as _progress_context_injection
    # leaves it, between the two call rows.
    ctx.progress_queue.put("🖥️ Injecting process info")
    runner.progress_callback("llm.calling", "llm", None, RETRY)
    flushed = asyncio.Event()
    ctx.progress_queue.put(("__flush__", flushed))

    task = asyncio.get_running_loop().create_task(runner.send_progress_messages())
    try:
        await asyncio.wait_for(flushed.wait(), timeout=5)
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    box = "```\n📤 Sending to LLM provider (gpt-5.2)\n🖥️ Injecting process info\n📤 Sending to LLM provider (gpt-5.2, retry 2)\n```"
    # One message total — never a separate send per call. The pump either
    # batched every row before the first send, or edited the bubble in place;
    # either way the final render of that one message is the shared box.
    assert len(adapter.sent) == 1
    assert adapter.sent[0].startswith("```\n📤 Sending to LLM provider")
    final = adapter.edited[-1][1] if adapter.edited else adapter.sent[0]
    assert final == box
