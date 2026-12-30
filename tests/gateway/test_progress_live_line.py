"""One live ``📤 Sending to <model>`` line, always last, on the editable card.

Drives the real ``TurnRunner.send_progress_messages`` pump. The card scenarios
come from ``internal/progresscard/testdata/card_scenarios.json``, which the Go
twin asserts too; the rest here is what only the pump has: wire calls,
permanent edit failure, "separate" grouping, fenced rows and response text.
"""

import asyncio
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway import progress_live_line
from gateway.platforms.base import SendResult
from gateway.run import _agent_status_queue_marker
from gateway.run_turn_runner import TurnRunner
from run_agent import AIAgent
from tests.gateway.test_progress_codebox_lanes import FENCED_ROW, FakeAdapter, StubRunner, _progress_context

_TABLE = json.loads(
    (Path(__file__).resolve().parents[2] / "internal/progresscard/testdata/card_scenarios.json").read_text("utf-8")
)
LIVE = _TABLE["live"]
LLM = LIVE["<llm>"]
BIG = "".join(f"{i:03d}." for i in range(80))
TEXT, PAIR = "Checking why the upload stalled", ("terminal", "terminal")


def box(*rows):
    return "```\n" + "\n".join(rows) + "\n```"


class WireAdapter(FakeAdapter):
    """Current text per message, every frame, and optional delivery failures."""

    edit_error = failed_send = late = None
    send_takes = edit_takes = turn_end = 0

    def __init__(self, limit=1936):
        super().__init__()
        self.MAX_MESSAGE_LENGTH = limit + 64
        self.bubbles, self.frames = {}, []
        self.in_flight, self.answered = asyncio.Event(), asyncio.Event()

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        await asyncio.sleep(0)  # a real send waits before the platform has the message
        result = await super().send(chat_id, content)
        late, self.late = self.late, None
        if len(self.sent) == self.failed_send or late in ("fail", "raise"):
            result = SendResult(success=False, error="boom")
        else:
            self.bubbles[result.message_id] = content
            self.frames.append(content)
        if self.send_takes:
            await asyncio.sleep(self.send_takes)
        if late:
            self.in_flight.set()
            await self.answered.wait()
        if late == "raise":
            raise ConnectionError("boom")
        return result

    async def edit_message(self, chat_id, message_id, content, **kwargs):
        self.frames.append(content)
        if self.edit_takes:
            await asyncio.sleep(self.edit_takes)
        if self.edit_error:
            return SendResult(success=False, error=self.edit_error)
        self.bubbles[message_id] = content
        return SendResult(success=True, message_id=message_id)


class Runner(StubRunner):
    def _build_stream_consumer_config(self, *_args, **_kwargs):
        return None, None


def start(adapter, ctx, interim=True):
    """A turn's pump and stream consumer, and an agent on its real interim callback."""
    runner, agent = TurnRunner(Runner(adapter), ctx), object.__new__(AIAgent)
    ctx.user_config, ctx.resolve_display_setting = {}, lambda *_: False
    ctx.interim_assistant_messages_enabled = interim
    consumer, _, interim_cb, wanted = runner._setup_stream_consumer("discord")
    agent.interim_assistant_callback = interim_cb if wanted else None
    return runner, agent, consumer, asyncio.gather(runner.send_progress_messages(), *([consumer.run()] if consumer else []))


def say(agent, text, *tools):
    """One model response: *text* next to a call of each of *tools*."""
    agent._emit_interim_assistant_message({"content": text, "tool_calls": [{"function": {"name": t}} for t in tools]})


async def flush(ctx):
    done = asyncio.Event()
    ctx.progress_queue.put(("__flush__", done))
    await asyncio.wait_for(done.wait(), timeout=15)


async def play(steps, limit=1936, grouping="accumulate", edit_error=None, failed_send=None):
    """Run ``steps`` through the live pump; returns (adapter, bubbles before cancel)."""
    adapter, ctx = WireAdapter(limit), _progress_context(grouping)
    adapter.edit_error, adapter.failed_send = edit_error, failed_send
    runner, agent, _, task = start(adapter, ctx)
    put = ctx.progress_queue.put
    await asyncio.sleep(0)  # the card opens before the first model response

    attempts = []
    for step in steps:
        verb, _, arg = step.partition(" ")
        if verb == "row":
            runner._progress_emit(arg)
        elif verb == "header":
            say(agent, arg, *PAIR)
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
            await flush(ctx)
        elif verb == "idle":
            await asyncio.sleep(2.2)
        elif verb == "reset":
            put(("__reset__",))
        elif verb == "refuse":
            adapter.edit_error = "forbidden"
        elif verb == "late":  # the next send is answered (arg) only after the turn has ended
            adapter.late = arg
        elif verb == "sending":
            await asyncio.wait_for(adapter.in_flight.wait(), timeout=5)
        elif verb in ("send_takes", "edit_takes"):  # seconds until each send or edit from here on is answered
            setattr(adapter, verb, float(arg))
        elif verb == "answer":  # answered before the turn ends, which then comes right after it
            adapter.answered.set()
            await asyncio.sleep(0.2)
        elif verb == "stop":
            ctx.agent_holder[0] = SimpleNamespace(is_interrupted=True)
        elif verb == "replaced":
            ctx._run_still_current = lambda: False
        elif verb == "notice":
            ctx._status_adapter = adapter
            put(_agent_status_queue_marker("agent.status", arg))
        elif verb == "hold":
            release = asyncio.Event()
            put(("__hold__", release))
            await flush(ctx)  # serviced while the pump is parked on the hold
            release.set()
        elif verb == "released":  # the narration of this hold or gate has landed before the pump gets to it
            release = (asyncio if arg == "hold" else threading).Event()
            release.set()
            put((f"__{arg}__", release))
    before = list(adapter.bubbles.values())
    began = time.monotonic()
    task.cancel()
    if "late never" not in steps:
        asyncio.get_running_loop().call_later(0.05, adapter.answered.set)
    await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), timeout=5)
    adapter.turn_end = time.monotonic() - began
    return adapter, before


async def turn(text, *tools, can_edit=True, interim=True, streamed="", stop=False, **fields):
    """Play one response, *text* next to *tools*; returns (adapter, stream consumer)."""
    adapter = (WireAdapter if can_edit else type("SendOnly", (WireAdapter,), {"edit_message": None}))()
    ctx = _progress_context("accumulate")
    for name, value in {"_status_adapter": adapter, **fields}.items():
        setattr(ctx, name, value)
    runner, agent, consumer, task = start(adapter, ctx, interim)
    agent._current_streamed_assistant_text = streamed
    agent.valid_tool_names = {*PAIR, "search_files", "read_file", "clarify", "delegate_claude_agent", "delegate_moe_answerers"}
    await asyncio.sleep(0)
    say(agent, text, *tools)
    ctx.agent_holder[0] = SimpleNamespace(is_interrupted=stop)
    for n, tool in enumerate(tools):
        runner.progress_callback("tool.started", tool, "", {"description": f"step {n}"})
    if consumer:
        assert await asyncio.to_thread(consumer.flush_pending_sync)
    if can_edit and ctx.progress_queue:
        await flush(ctx)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    return adapter, consumer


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
async def test_header_stays_on_top_of_an_oversized_row():
    adapter, _ = await play(["row T1", "llm 1", "header Reading the log", f"row {BIG}", "flush"], limit=136)
    first, second, *rest = [text[4:-4] for text in adapter.bubbles.values()]
    header, head = second.split("\n")
    assert (first, header, "".join([head, *rest])) == ("T1", "Reading the log", BIG)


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
    (["row T1", "row T2", "idle"], {"failed_send": 1}, [["T1", "T2"]]),
    ([f"row {BIG[:70]}", "flush", f"row {BIG[-70:]}", "idle"], {"limit": 136, "failed_send": 2}, [[BIG[:70]], [BIG[-70:]]]),
], ids=["failed overflow send", "throttled separate row", "separate row before a hold",
        "failed first send, then idle to the end", "failed overflow send, then idle to the end"])
@pytest.mark.asyncio
async def test_every_row_is_shown_once(steps, options, rows):
    adapter, _ = await play(steps, **options)
    assert list(adapter.bubbles.values()) == [box(*bubble) for bubble in rows]


CARD = ["header Head", "row T1", "row T2", "sending"]
LONG = [letter * 70 for letter in "ABCDE"]
LATE = ["row T1", "row T2", "sending"]
REFUSED = ["row T0", "flush", "refuse", "row T1", "flush"]
WAITING = ["row T2", "row T3", "llm 1", "row T4", "sending"]


@pytest.mark.parametrize("steps, options, cards", [
    (["late accept", *CARD], {}, [["Head", "T1", "T2"]]),
    (["late accept", *CARD, "row T3"], {}, [["Head", "T1", "T2", "T3"]]),
    (["late fail", *CARD, "row T3"], {}, [["Head", "T1", "T2", "T3"]]),
    (["late raise", *CARD], {}, [["Head", "T1", "T2"]]),
    (["late raise", *CARD, "answer"], {}, [["Head", "T1", "T2"]]),
    (["late fail", *CARD, "reset", "row T3"], {}, [["Head", "T1", "T2"], ["T3"]]),
    (["late never", *CARD, "row T3", "header More"], {}, [["Head", "T1", "T2"]]),
    (["late accept", *CARD, "stop"], {}, [["Head", "T1", "T2"]]),
    (["late fail", *CARD, "stop"], {}, [["Head"]]),
    # Overflow: the send in flight opens the next bubble, or the first of several.
    ([f"row {LONG[0]}", "flush", "late accept", "header Head", f"row {LONG[1]}", "sending"], {"limit": 136},
     [[LONG[0]], ["Head", LONG[1]]]),
    (["late accept", *(f"row {row}" for row in LONG), "sending"], {"limit": 136}, [[row] for row in LONG]),
    # The card's edit is refused, so what it lacks is sent below it.
    (["row T0", "flush", "refuse", "late accept", *CARD], {}, [["T0"], ["Head", "T1", "T2"]]),
    (["row T0", "flush", "refuse", "late never", *CARD], {}, [["T0"], ["Head", "T1", "T2"]]),
    # Rows are owed like a header: after an overflow, on a first card and below a refused one.
    ([f"row {LONG[0]}", "flush", "late fail", f"row {LONG[1]}", "sending"], {"limit": 136}, [[LONG[0]], [LONG[1]]]),
    ([f"row {LONG[0]}", "flush", "late raise", f"row {LONG[1]}", "sending"], {"limit": 136}, [[LONG[0]], [LONG[1]]]),
    (["header Head", *(f"row {row}" for row in LONG[:2]), "flush", "late fail", *(f"row {row}" for row in LONG[2:]), "sending"],
     {"limit": 236}, [["Head", *LONG[:3]], LONG[3:]]),
    (["late fail", *LATE], {}, [["T1", "T2"]]),
    (["row T0", "flush", "refuse", "late raise", *LATE], {}, [["T0"], ["T1", "T2"]]),
    # A card that already refused an edit: the send in flight carries one row, the end of the turn sends the rest.
    ([*REFUSED, "late accept", *WAITING], {}, [["T0"], ["T1"], ["T2"], ["T3", "", "T4"]]),
    ([*REFUSED, "late fail", *WAITING], {}, [["T0"], ["T1"], ["T2", "T3", "", "T4"]]),
    ([*REFUSED, "late never", *WAITING], {}, [["T0"], ["T1"], ["T2"]]),
    ([*REFUSED, "late accept", *WAITING, "stop"], {}, [["T0"], ["T1"], ["T2"]]),
    ([*REFUSED, "late accept", *WAITING, "replaced"], {}, [["T0"], ["T1"], ["T2"]]),
    # "separate" keeps one message per row, also at the end of the turn.
    (["row T0", "flush", "late accept", *LATE], {"grouping": "separate"}, [["T0"], ["T1"], ["T2"]]),
    # But not after an unanswered send, by a replaced run or as separate messages.
    ([f"row {LONG[0]}", "flush", "late never", "header Head", f"row {LONG[1]}", "sending", "row T3"], {"limit": 136},
     [[LONG[0]], ["Head", LONG[1]]]),
    (["row T0", "flush", "refuse", "late fail", *LATE, "replaced"], {}, [["T0"]]),
    (["row T0", "flush", "late fail", *LATE], {"grouping": "separate"}, [["T0"]]),
])
@pytest.mark.asyncio
async def test_a_send_in_flight_when_the_turn_ends_is_neither_repeated_nor_lost(steps, options, cards, monkeypatch):
    monkeypatch.setattr(TurnRunner, "_PROGRESS_SEND_TIMEOUT_S", 0.3)
    adapter, _ = await play(steps, **options)
    assert list(adapter.bubbles.values()) == [box(*rows) for rows in cards]
    assert adapter.frames[-2:-1] != adapter.frames[-1:]  # the last write changed something
    assert asyncio.all_tasks() == {asyncio.current_task()}


MANY = [f"{n:02d}" + "x" * 68 for n in range(12)]


@pytest.mark.parametrize("steps, options, cards", [
    ([f"row {row}" for row in MANY], {"limit": 136}, [[row] for row in MANY]),
    ([*REFUSED, *(f"row {row}" for row in MANY[:8])], {}, [["T0"], ["T1"], MANY[:8]]),
    ([f"row {MANY[0]}", "flush", "refuse", f"row {MANY[1]}", "row T2", "row T3"], {"limit": 136}, [[MANY[0]], [MANY[1], "T2", "T3"]]),
    ([*REFUSED, f"row {BIG}", "row T2"], {"limit": 136}, [["T0"], ["T1"], [BIG[:128]], [BIG[128:256]], [BIG[256:], "T2"]]),
], ids=["overflow", "refused card", "overflow of a card not yet refused", "oversized row of a refused card"])
@pytest.mark.asyncio
async def test_the_end_of_the_turn_delivers_every_waiting_row_once(steps, options, cards):
    adapter, _ = await play(steps, **options)
    assert list(adapter.bubbles.values()) == [box(*rows) for rows in cards]


@pytest.mark.parametrize("steps, sends", [
    # Every answer comes in time, but there are far more of them than the total has room for.
    (["send_takes 0.3", *(f"row {row}" for row in MANY)], range(1, 12)),
    # The total is gone before the send starts, here because the edit it follows is refused too late.
    ([f"row {MANY[0]}", "flush", "refuse", "edit_takes 1.1", *(f"row {row}" for row in MANY[1:3])], [1]),
], ids=["slow sends", "no time left for the first send"])
@pytest.mark.asyncio
async def test_slow_sends_hold_up_the_end_of_the_turn_only_until_the_total(steps, sends, monkeypatch, caplog):
    monkeypatch.setattr(TurnRunner, "_PROGRESS_SEND_TIMEOUT_S", 0.5)
    monkeypatch.setattr(TurnRunner, "_PROGRESS_SENDS_TOTAL_S", 1.0)
    adapter, _ = await play(steps, limit=136)
    assert len(adapter.sent) in sends
    assert adapter.sent == [box(row) for row in MANY[:len(adapter.sent)]]  # in order, none repeated
    assert adapter.turn_end < 3
    assert len([r for r in caplog.records if r.name == "gateway.run" and r.levelname == "WARNING"]) == 1
    assert asyncio.all_tasks() == {asyncio.current_task()}


@pytest.mark.parametrize("behind", [["reset", "notice N"], ["notice N"]], ids=["queued", "taken off the queue"])
@pytest.mark.asyncio
async def test_a_notice_behind_a_send_in_flight_still_arrives_when_the_turn_ends(behind):
    adapter, _ = await play([*REFUSED[:3], "late accept", "row T1", *behind, "sending"])
    assert list(adapter.bubbles.values()) == [box("T0"), box("T1"), "N"]


@pytest.mark.parametrize("marker", ["hold", "gate"])
@pytest.mark.parametrize("steps, options, first", [
    (["row T1", "idle", "late accept"], {"failed_send": 1}, []),
    ([*REFUSED[:3], "late accept", "row T1"], {}, [["T0"]]),
], ids=["failed first send", "refused edit"])
@pytest.mark.asyncio
async def test_the_pump_ends_with_a_turn_that_ends_during_the_send_before_a_released_hold(steps, options, first, marker):
    adapter, _ = await play([*steps, f"released {marker}", "row T2", "notice N", "sending"], **options)
    assert list(adapter.bubbles.values()) == [*(box(*rows) for rows in [*first, ["T1"], ["T2"]]), "N"]
    assert adapter.turn_end < 2
    assert asyncio.all_tasks() == {asyncio.current_task()}


def tool_event(kind):
    return {"type": f"tool.{kind}", "tool_call_id": "1", "tool_name": "terminal"}


@pytest.mark.parametrize("call, first, last, states", [
    ("edit_message", ["T1", ("__flush__", asyncio.Event())], "T2", [box("T1"), box("T1", "T2")]),
    ("send_native_task_card_progress", [tool_event("started")], tool_event("completed"), ["in_progress", "complete"]),
], ids=["card", "native task card"])
@pytest.mark.asyncio
async def test_the_pump_ends_with_a_turn_that_ends_just_as_an_answer_arrives(call, first, last, states):
    """Before Python 3.12 the adapter's own ``asyncio.wait_for`` returns that answer and drops the cancel."""
    adapter, ctx = WireAdapter(), _progress_context("accumulate")
    asked, answer, shown = asyncio.Event(), asyncio.get_running_loop().create_future(), []

    async def transport(content=None, tasks=None, **_):
        shown.append(tasks[0]["status"] if tasks else content)
        asked.set()
        return await asyncio.wait_for(answer, timeout=5)

    setattr(adapter, call, transport)
    ctx._native_slack_task_cards = call != "edit_message"
    task = asyncio.create_task(TurnRunner(Runner(adapter), ctx).send_progress_messages())
    for item in first:
        ctx.progress_queue.put(item)
    await asyncio.wait_for(asked.wait(), timeout=5)
    ctx.progress_queue.put(last)
    answer.set_result(SendResult(success=True, message_id="m1"))
    task.cancel()
    await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), timeout=2)
    assert shown == states


@pytest.mark.asyncio
async def test_a_task_card_ends_on_its_last_state_when_the_turn_ends_during_its_fallback_send():
    adapter, ctx = WireAdapter(), _progress_context("accumulate")
    adapter.send_native_task_card_progress = AsyncMock(return_value=SendResult(success=False, error="boom"))
    adapter.late, adapter.edit_takes, ctx._native_slack_task_cards = "accept", 0.01, True
    task = asyncio.create_task(TurnRunner(Runner(adapter), ctx).send_progress_messages())
    ctx.progress_queue.put(tool_event("started"))
    await asyncio.wait_for(adapter.in_flight.wait(), timeout=5)
    ctx.progress_queue.put(tool_event("completed"))
    task.cancel()
    asyncio.get_running_loop().call_later(0.05, adapter.answered.set)
    await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), timeout=2)
    assert list(adapter.bubbles.values()) == ["Mesmer is working\n- terminal - complete"]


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


@pytest.mark.parametrize("case", _TABLE["headers"], ids=lambda c: c["name"])
def test_header_decision_matches_the_shared_table(case):
    args = {key: value for key, value in case.items() if key not in ("name", "header")}
    assert progress_live_line.batch_header(**args) == case["header"]


@pytest.mark.asyncio
async def test_short_text_heads_its_rows_on_one_card_and_is_never_a_message():
    adapter, consumer = await turn(TEXT, "terminal", "search_files", "read_file", "terminal", "read_file")
    assert list(adapter.bubbles.values()) == [box(
        TEXT, "💻 Step 0", "🔎 Searching files to step 1", "📖 Reading to step 2", "💻 Step 3", "📖 Reading to step 4")]
    assert [text for text in adapter.frames if TEXT in text and not text.startswith("```")] == []
    assert consumer.has_durably_delivered_text(TEXT)  # an identical final is not sent again


@pytest.mark.parametrize("case", _TABLE["messages"], ids=lambda c: c["name"])
@pytest.mark.asyncio
async def test_other_text_stays_one_message_of_its_own(case):
    (adapter, _), (bare, _) = await asyncio.gather(
        *(turn(text, *case["tools"], **case.get("turn", {})) for text in (case["text"], "")))
    assert [frame for frame in adapter.frames if case["text"] in frame] == [case["text"]]
    assert list(adapter.bubbles.values()) == [case["text"], *bare.bubbles.values()]  # same rows as without the text


@pytest.mark.parametrize("options", [{"interim": False}, {"streamed": TEXT}])
@pytest.mark.asyncio
async def test_text_that_is_hidden_or_already_shown_is_not_repeated_on_the_card(options):
    adapter, _ = await turn(TEXT, *PAIR, **options)
    assert adapter.frames and not any(TEXT in frame for frame in adapter.frames)


@pytest.mark.asyncio
async def test_a_stop_before_the_first_row_keeps_the_text():
    adapter, _ = await turn(TEXT, *PAIR, stop=True)
    assert list(adapter.bubbles.values()) == [box(TEXT)]


@pytest.mark.asyncio
async def test_a_header_is_redacted():
    adapter, _ = await turn("Checking key sk-proj-abcdefghijklmnopqrstuvwxyz123456", *PAIR)
    (card,) = adapter.bubbles.values()
    assert card.startswith("```\nChecking key ") and "klmnop" not in card
