"""One live ``📤 Sending to <model>`` line, always last, on the editable card.

Drives the real ``TurnRunner.send_progress_messages`` pump. The card scenarios
come from ``internal/progresscard/testdata/card_scenarios.json``, which the Go
twin asserts too; the rest here is what only the pump has: wire calls,
permanent edit failure, "separate" grouping and fenced rows.
"""

import asyncio
import json
from pathlib import Path

import pytest

from gateway.platforms.base import SendResult
from gateway.run_turn_runner import TurnRunner
from tests.gateway.test_progress_codebox_lanes import FENCED_ROW, FakeAdapter, StubRunner, _progress_context

_TABLE = json.loads(
    (Path(__file__).resolve().parents[2] / "internal/progresscard/testdata/card_scenarios.json").read_text("utf-8")
)
LIVE = _TABLE["live"]
LLM = LIVE["<llm>"]
BIG = "".join(f"{i:03d}." for i in range(80))


def box(*rows):
    return "```\n" + "\n".join(rows) + "\n```"


class WireAdapter(FakeAdapter):
    """Current text per message, every frame, and optional delivery failures."""

    edit_error = failed_send = None

    def __init__(self, limit=1936):
        super().__init__()
        self.MAX_MESSAGE_LENGTH = limit + 64
        self.bubbles, self.frames = {}, []

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        result = await super().send(chat_id, content)
        if len(self.sent) == self.failed_send:
            return SendResult(success=False, error="boom")
        self.bubbles[result.message_id] = content
        self.frames.append(content)
        return result

    async def edit_message(self, chat_id, message_id, content, **kwargs):
        self.frames.append(content)
        if self.edit_error:
            return SendResult(success=False, error=self.edit_error)
        self.bubbles[message_id] = content
        return SendResult(success=True, message_id=message_id)


async def play(steps, limit=1936, grouping="accumulate", edit_error=None, failed_send=None):
    """Run ``steps`` through the live pump; returns (adapter, bubbles before cancel)."""
    adapter, ctx = WireAdapter(limit), _progress_context(grouping)
    adapter.edit_error, adapter.failed_send = edit_error, failed_send
    runner = TurnRunner(StubRunner(adapter), ctx)
    put = ctx.progress_queue.put
    task = asyncio.create_task(runner.send_progress_messages())

    async def flush():
        done = asyncio.Event()
        put(("__flush__", done))
        await asyncio.wait_for(done.wait(), timeout=15)

    attempts = []
    for step in steps:
        verb, _, arg = step.partition(" ")
        if verb == "row":
            runner._progress_emit(arg)
        elif verb == "llm":
            attempts.append(int(arg))
            runner.progress_callback("llm.calling", "llm", None, {
                "model": "gpt-5.2", "attempt": attempts[-1], "call": len(attempts)})
        elif verb == "served":
            runner.progress_callback("llm.served", "llm", None, {
                "model": "claude-opus-5-6", "attempt": attempts[int(arg) - 1], "call": int(arg)})
        elif verb == "fold":
            put(("__dedup__", arg, 1))
        elif verb == "flush":
            await flush()
        elif verb == "idle":
            await asyncio.sleep(2.2)
        elif verb == "reset":
            put(("__reset__",))
        elif verb == "refuse":
            adapter.edit_error = "forbidden"
        elif verb == "hold":
            release = asyncio.Event()
            put(("__hold__", release))
            await flush()  # serviced while the pump is parked on the hold
            release.set()
    before = list(adapter.bubbles.values())
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    return adapter, before


def assert_well_formed(frame):
    rows = frame.split("\n")[1:-1]
    live = [i for i, row in enumerate(rows) if row in LIVE.values()]
    assert live in ([], [len(rows) - 1]), frame
    assert rows[0] and rows[-1] and "\n\n\n" not in frame, frame
    assert not live or len(rows) == 1 or rows[-2], frame


@pytest.mark.parametrize("scenario", _TABLE["scenarios"], ids=lambda s: s["name"])
@pytest.mark.asyncio
async def test_pump_matches_the_shared_scenario(scenario):
    adapter, before = await play(scenario["steps"], scenario.get("limit", 1936))
    for state, got in (("open", before), ("closed", list(adapter.bubbles.values()))):
        assert got == [box(*(LIVE.get(row, row) for row in bubble)) for bubble in scenario[state]], state
    for frame in adapter.frames:
        assert_well_formed(frame)
    assert len(adapter.frames) <= scenario["max_calls"]


@pytest.mark.asyncio
async def test_oversized_row_after_a_batch_keeps_every_character_and_its_counter():
    adapter, _ = await play(
        ["row T1", "llm 1", "flush", f"row {BIG}", "llm 1", "flush", f"fold {BIG}", "flush", "row T2", "flush"], limit=136)
    first, *middle, last = [text[4:-4] for text in adapter.bubbles.values()]
    tail, gap, after = last.split("\n")
    assert first == "T1"
    assert "".join(middle) + tail == f"{BIG} (×2)"
    assert (gap, after) == ("", "T2")


@pytest.mark.asyncio
async def test_fenced_rows_never_produce_a_blank_box():
    adapter, before = await play(["row T1", "llm 1", f"row {FENCED_ROW}", "llm 1", "row T2", "llm 1", "flush"])
    assert before == ["\n\n".join([box("T1"), FENCED_ROW, box("T2", LLM)])]
    assert list(adapter.bubbles.values()) == ["\n\n".join([box("T1"), FENCED_ROW, box("T2")])]


@pytest.mark.parametrize("steps, failed_send, later", [
    (["flush", "row T3", "flush", "llm 1", "flush"], None, [box(LLM), box("T3"), box(LLM)]),
    # The fallback send fails too: the next flush delivers it, and no row the card already shows.
    (["flush", "flush"], 2, [box(LLM)]),
])
@pytest.mark.asyncio
async def test_rows_still_deliver_after_a_permanent_edit_failure(steps, failed_send, later):
    adapter, _ = await play(["row T1", "llm 1", "row T2", "llm 1", *steps], edit_error="forbidden", failed_send=failed_send)
    assert list(adapter.bubbles.values()) == [box("T1", "", "T2", LLM), *later]


@pytest.mark.parametrize("steps, options, rows", [
    # A failed send is tried again with the next write, like the first send of a card.
    ([f"row {BIG[:70]}", "flush", f"row {BIG[-70:]}", "flush", "row T3", "flush"], {"limit": 136, "failed_send": 2},
     [[BIG[:70]], [BIG[-70:], "T3"]]),
    (["row T1", "row T2", "idle"], {"grouping": "separate"}, [["T1"], ["T2"]]),
    (["row T1", "row T2", "hold", "row T3", "flush"], {"grouping": "separate"}, [["T1"], ["T2"], ["T3"]]),
], ids=["failed overflow send", "throttled separate row", "separate row before a hold"])
@pytest.mark.asyncio
async def test_every_row_is_shown_once(steps, options, rows):
    adapter, _ = await play(steps, **options)
    assert list(adapter.bubbles.values()) == [box(*bubble) for bubble in rows]


@pytest.mark.asyncio
async def test_separate_grouping_sends_every_line_as_its_own_message():
    steps = ["llm 1", "flush", "row T1", "flush", "llm 1", "flush", "row T2", "flush"]
    adapter, _ = await play(steps, grouping="separate")
    assert adapter.frames == [box(LLM), box("T1"), box(LLM), box("T2")]


@pytest.mark.parametrize("edit_error, grouping", [("forbidden", "accumulate"), (None, "separate")])
@pytest.mark.asyncio
async def test_a_correction_that_cannot_edit_the_line_sends_nothing(edit_error, grouping):
    adapter, before = await play(["llm 1", "flush", "served 1", "idle"], grouping=grouping, edit_error=edit_error)
    assert before == adapter.sent == [box(LLM)]
    assert len(adapter.frames) == (2 if edit_error else 1)  # one refused edit, never retried
