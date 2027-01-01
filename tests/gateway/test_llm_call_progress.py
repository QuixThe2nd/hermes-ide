"""Gateway routing of ``llm.calling`` progress events: rows ride the SAME
progress card as the injection lines (one fenced box, accumulated and
edited in place), gated by display.tool_progress like every progress row."""

import asyncio
import importlib

import pytest

from tests.gateway.test_progress_codebox_lanes import (
    FakeAdapter,
    StubRunner,
    _progress_context,
)

FIRST = {"model": "gpt-5.2", "attempt": 1, "call": 1}
RETRY = {"model": "gpt-5.2", "attempt": 2, "call": 2}


def _run_ctx(grouping=None):
    ctx = _progress_context(grouping=grouping) if grouping else _progress_context()
    cls = importlib.import_module("gateway.run_turn_runner").TurnRunner
    return cls(StubRunner(FakeAdapter()), ctx), ctx


def test_rows_carry_the_model_and_number_retries():
    runner, ctx = _run_ctx()
    runner.progress_callback("llm.calling", "llm", None, FIRST)
    runner.progress_callback("llm.calling", "llm", None, RETRY)
    assert [ctx.progress_queue.get_nowait() for _ in range(2)] == [
        "💭 gpt-5.2 is thinking",
        "💭 gpt-5.2 is thinking (attempt 2)",
    ]


def test_tool_progress_off_suppresses_the_line():
    runner, ctx = _run_ctx()
    ctx.tool_progress_enabled = False
    runner.progress_callback("llm.calling", "llm", None, FIRST)
    runner.progress_callback("llm.served", "llm", None, FIRST)
    assert ctx.progress_queue.empty()


def test_junk_args_never_render():
    """A non-dict payload is a broken caller: drop it, never guess a row."""
    runner, ctx = _run_ctx()
    runner.progress_callback("llm.calling", "llm", None, None)
    assert ctx.progress_queue.empty()


@pytest.mark.asyncio
async def test_rows_join_the_accumulated_fenced_card():
    """Same card as the injection lines: one message, with only the newest call line, last."""
    runner, ctx = _run_ctx(grouping="accumulate")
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
    # One message total — never a separate send per call, never two call lines.
    assert adapter.sent == ["```\n🖥️ Injecting process info\n"
                            "💭 gpt-5.2 is thinking (attempt 2)\n```"]


@pytest.mark.asyncio
async def test_platform_without_edits_gets_no_message_from_a_correction():
    class SendOnlyAdapter(FakeAdapter):
        edit_message = None

    runner, ctx = _run_ctx(grouping="accumulate")
    adapter = runner._runner._adapter = SendOnlyAdapter()
    runner.progress_callback("llm.calling", "llm", None, FIRST)
    runner.progress_callback("llm.served", "llm", None, {**FIRST, "model": "claude-opus-5-6"})
    await runner.send_progress_messages()
    assert adapter.sent == [] and ctx.progress_queue.empty()
