"""Regression: a deleted progress bubble is reposted, never left frozen.

Live symptom: the bar froze at its last state, one ERROR line per tick, and the
channel filled with one message per tool row. Cause: ``edit_message`` in
plugins/platforms/discord/adapter.py raised NotFound (404 / error code 10008
"Unknown Message") for a bubble deleted between ticks; the inner except only
handled length overflow and re-raised, so the outer catch-all logged an ERROR
with a traceback and returned an untyped ``SendResult(success=False)``, and
``_progress_send_or_edit`` set ``can_edit=False`` for the rest of the turn.

Recovery: the adapter reports ``error_kind="not_found"`` for a deleted target and
``_edit_progress_message`` reposts the bubble text, adopting the new message id.
"""

import queue as queue_mod

import pytest

from gateway.config import Platform
from gateway.platforms.base import SendResult
from gateway.run_turn_runner import TurnRunner
from gateway.session import SessionSource
from gateway.turn_context import TurnContext

GONE = "404 Not Found (error code: 10008): Unknown Message"


class FakeAdapter:
    """Editable progress bubble that can be deleted out from under the lane."""

    MAX_MESSAGE_LENGTH = 2000
    name = "discord"

    def __init__(self, dead=(), retryable=False, send_fails=False):
        self.dead, self.retryable, self.send_fails = set(dead), retryable, send_fails
        self.edited, self.sent, self._next = [], 0, 1

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        self.sent += 1
        if self.send_fails:
            return SendResult(success=False, error=GONE, error_kind="not_found")
        self._next += 1
        return SendResult(success=True, message_id=f"msg-{self._next}")

    async def edit_message(self, chat_id, message_id, content, **kwargs):
        self.edited.append(message_id)
        if message_id in self.dead:
            return SendResult(
                success=False, error=GONE, error_kind="not_found", retryable=self.retryable
            )
        return SendResult(success=True, message_id=message_id)

    async def send_typing(self, chat_id, metadata=None):
        pass

    def format_tool_preview(self, preview, **kwargs):
        return getattr(preview, "text", preview)


class StubRunner:
    def __init__(self, adapter):
        self._adapter = adapter
        self.adapters = {}

    def _adapter_for_source(self, source):
        return self._adapter

    def _delivery_adapter_for(self, source):
        return self._adapter


def _runner(adapter):
    ctx = TurnContext(
        source=SessionSource(platform=Platform.DISCORD, chat_id="c1", user_id="u1"),
        _run_still_current=lambda: True,
        progress_mode="describe",
        progress_grouping="accumulate",
        tool_progress_enabled=True,
        progress_queue=queue_mod.Queue(),
    )
    runner = TurnRunner(StubRunner(adapter), ctx)
    st = runner._progress_edit_state(adapter)
    st.progress_msg_id, st.progress_lines = "msg-1", ["row"]
    return runner, st


@pytest.mark.asyncio
async def test_deleted_bubble_is_reposted_and_new_id_adopted():
    adapter = FakeAdapter(dead={"msg-1"})
    runner, st = _runner(adapter)

    result = await runner._edit_progress_message(st, "msg-1", "bubble text")

    assert getattr(result, "success", False) is True
    assert str(result.message_id) == "msg-2"
    assert st.progress_msg_id == "msg-2"
    # The next tick edits the new bubble: the dead id stopped being the target.
    await runner._edit_progress_message(st, st.progress_msg_id, "bubble text 2")
    assert adapter.edited[-1] == "msg-2"


@pytest.mark.asyncio
async def test_retryable_failure_keeps_the_same_target():
    adapter = FakeAdapter(dead={"msg-1"}, retryable=True)
    runner, st = _runner(adapter)

    result = await runner._edit_progress_message(st, "msg-1", "bubble text")

    assert getattr(result, "success", False) is False
    assert st.progress_msg_id == "msg-1"
    assert adapter.sent == 0, "a connection-shaped failure must not stack a second bubble"


@pytest.mark.asyncio
async def test_repost_that_fails_too_does_not_loop():
    adapter = FakeAdapter(dead={"msg-1"}, send_fails=True)
    runner, st = _runner(adapter)
    result = await runner._edit_progress_message(st, "msg-1", "bubble text")

    assert getattr(result, "success", False) is False
    assert st.progress_msg_id == "msg-1"
    assert adapter.sent == 1, "exactly one repost attempt, never a loop"