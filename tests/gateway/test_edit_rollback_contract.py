"""The gateway's edit rules and their Go twin (internal/editrollback) read one case table."""

import asyncio
import dataclasses
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from gateway import edit_rollback as er
from gateway.config import PlatformConfig
from gateway.platforms.base import SendResult
from plugins.platforms.discord.adapter import DiscordAdapter

CASES = json.loads(
    (Path(__file__).resolve().parents[2] / "internal/editrollback/testdata/cases.json").read_text("utf-8"))
EDIT = er.Edit("10", "7", "new", "new text")


def cases(section):
    return pytest.mark.parametrize("case", [pytest.param(c, id=c.get("name")) for c in CASES[section]])


def rows_of(specs):
    fields = ("id", "turn", "message_id", "parts", "steered", "author", "text", "tools")
    return [er.Row(active=not s.get("compacted"), **{k: s[k] for k in fields if k in s}) for s in specs]


def running_of(spec):
    return er.Running(**spec) if spec else None


@cases("digests")
def test_digest(case):
    assert er.digest(case["text"]) == case["digest"]


@cases("newer")
def test_newer(case):
    assert er.newer(case["edit"], case["seen"]) is case["newer"]


@cases("raw_edits")
def test_raw_edit(case):
    assert er.admit_raw_edit(case["message_id"], case["micros"], case["text"], case["cached"],
                             from_bot=case.get("from_bot", False), bot_id="99") == case["edit_id"]


@cases("events")
def test_event_frame_and_identity(case):
    assert er.frame_type(case["edit_id"], case["applied"]) == case["frame"]
    assert list(er.event_identity(case["edit_id"], case["message_id"], case["text"])) == case["identity"]


@cases("merges")
def test_merge(case):
    assert er.merge_parts(case["parts"], case["text"], case["incoming"], case["incoming_text"]) == case["merged"]


@cases("replacements")
def test_replacement(case):
    expected = None if case["result"] is None else (case["result"], case["new_text"])
    assert er.replace_part(case["parts"], case["text"], case["edited"]) == expected


def event_of(spec):
    files = spec["attachments"]
    return SimpleNamespace(message_parts=spec["parts"], text=spec["text"], source=SimpleNamespace(user_id="sender"),
                           message_author=spec["author"], media_urls=files, media_types=files,
                           media_text_inlined=files, message_type=bool(files))


@cases("waiting")
def test_waiting(case):
    waiting, result = event_of(case["before"]), {"not waiting": None, "settled": True, "inseparable": False}
    assert er.replace_waiting(waiting, event_of(case["edit"])) is result[case["result"]]
    assert waiting == event_of(case["after"])


@cases("stored")
def test_stored_message(case):
    row = er.stored_row(case["message"], True, case["text"], case["from_person"])
    assert row == rows_of([{**case["row"], "text": case["text"]}])[0]


@cases("decisions")
def test_decision(case):
    edit = dataclasses.replace(EDIT, unanswered=case.get("unanswered", False))
    decision = er.decide(edit, rows_of(case.get("rows", [])), running_of(case.get("running")))
    assert decision == er.Decision(**case["decision"])


@cases("removals")
def test_removed_messages(case):
    rows = rows_of(case["rows"])
    assert er.undone(rows, case["turns"]) == case["row_id"]
    assert er.removed(rows, case["row_id"], case.get("edited", "")) == case["removed"]


@cases("ledgers")
def test_recovery_ledger(case, tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("DISCORD_MISSED_MESSAGE_BACKFILL", "true")
    monkeypatch.setenv("DISCORD_MISSED_MESSAGE_BACKFILL_MAX_ATTEMPTS", "2")
    adapter = DiscordAdapter(PlatformConfig(enabled=True, token="fake-token"))
    messages = {i: SimpleNamespace(id=i, channel=SimpleNamespace(id="42")) for i in ("9", "10", "11")}
    for message in messages.values():
        adapter._record_discord_message_seen(message, status="discovered")
    replaced = []
    for step, *ids in case["steps"]:
        if step == "answer":
            adapter._record_discord_response(reply_to=ids[0], result=SendResult(success=True), content="", final=True)
        elif step == "attempt":
            adapter._record_recovery_attempt(messages[ids[0]], status="queued")
        elif step == "settle":
            replaced = asyncio.run(adapter.settle_messages(ids[1:], ids[0]))
        else:
            asyncio.run(adapter.restore_messages(replaced))
    assert [i for i in messages if not asyncio.run(adapter.message_answered(i))
            and not adapter._discord_message_attempts_exhausted(i)] == case["due"]
    assert adapter._discord_recovery_cursor("42") == case["cursor"]


@cases("retries")
def test_retry(case):
    assert er.retried(rows_of(case["rows"])) == (case["parts"], case["author"])


class Session:
    def __init__(self, case):
        self.case, self.steps, self.interrupted = case, [], False

    def taken(self):
        return "taken_at" in self.case and any(step.startswith(self.case["taken_at"]) for step in self.steps)

    async def stop(self):
        self.steps.append("stop")
        self.interrupted = bool(self.case.get("running")) and not self.case.get("untouched")
        if self.case.get("stop_fails"):
            raise TimeoutError("still writing")

    async def load(self):
        self.steps.append("load")
        if self.case.get("load_fails"):
            raise OSError("database is locked")
        return rows_of(self.case.get("after", self.case["rows"]))

    async def settle(self, removed):
        self.steps.append(" ".join(["settle", *removed]))
        if self.case.get("settle_fails"):
            raise OSError("the ledger is locked")

    async def restore(self):
        self.steps.append("restore")

    async def drop(self):
        self.steps.append("drop")

    async def rewind(self, row_id):
        self.steps.append(f"rewind {row_id}")
        if self.case.get("rewind_fails"):
            raise RuntimeError("history changed")

    async def say(self, text):
        self.steps.append(f"say {text}")

    def run(self):
        self.steps.append("run")

    async def release(self):
        self.steps.append("release")


@cases("sequences")
def test_sequence(case):
    rows, running = rows_of(case["rows"]), running_of(case.get("running"))
    turn = "reply-1" if running else ""
    seen = er.take(rows, er.decide(EDIT, rows, running), turn)
    session = Session(case)
    assert asyncio.run(er.rollback(EDIT, seen, running, turn, session)) is case["ran"]
    assert session.steps == case["steps"]


@cases("handovers")
def test_handover(case):
    assert er.hands_over(case["draining"], case["replying"], case["confirmed"]) is case["hands_over"]


@cases("refusals")
def test_refusal(case):
    assert er.refuses(case["draining"], case["successor"]) is case["refuses"]


def test_texts():
    assert [er.confirm_text(c["later"], c["tools"]) for c in CASES["confirm_texts"]] == [
        c["text"] for c in CASES["confirm_texts"]]
    assert [er.explain_text(c["reason"]) for c in CASES["explain_texts"]] == [c["text"] for c in CASES["explain_texts"]]
