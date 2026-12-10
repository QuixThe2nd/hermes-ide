"""A leftover /steer must survive alongside a queued/interrupt follow-up.

A text follow-up sent while the agent is executing tools degrades to ``steer()``
(``run_agent.py`` ``_executing_tools`` path) and returns True, so the gateway
does not queue it. If the turn is interrupted before that steer drains into a
tool result, the finalizer hands it back as ``result["pending_steer"]``.

When a second follow-up is ALSO pending (the queued event in the adapter's
pending slot, or an ``interrupt_message``), the drain must deliver both texts —
the steer arrived first, so it leads — instead of discarding the steer because
``pending``/``pending_event`` was already set.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.platforms.base import Platform, SessionSource, build_session_key
from gateway.platforms.event import MessageEvent, MessageType


def _make_event(text="queued follow-up", chat_id="123"):
    source = SessionSource(
        platform=Platform.DISCORD,
        chat_id=chat_id,
        chat_type="dm",
        user_id="user1",
    )
    return MessageEvent(
        text=text,
        message_type=MessageType.TEXT,
        source=source,
        message_id="msg1",
    )


def _make_runner():
    from gateway.run import GatewayRunner

    runner = object.__new__(GatewayRunner)
    runner._running_agents = {}
    runner._running_agents_ts = {}
    runner._pending_messages = {}
    runner._busy_ack_ts = {}
    runner._draining = False
    runner._busy_text_mode = "interrupt"
    runner.adapters = {}
    runner.config = MagicMock()
    runner.config.group_sessions_per_user = True
    runner.config.thread_sessions_per_user = False
    runner.session_store = None
    runner.hooks = MagicMock()
    runner.hooks.emit = AsyncMock()
    runner.pairing_store = MagicMock()
    runner.pairing_store.is_approved.return_value = True
    runner._is_user_authorized = lambda _source: True
    return runner


def _make_adapter():
    adapter = MagicMock()
    adapter._pending_messages = {}
    # Mirror BasePlatformAdapter.get_pending_message: consume the slot.
    adapter.get_pending_message = lambda key=None: adapter._pending_messages.pop(key, None)
    return adapter


def _assert_steer_leads(pending, steer, followup):
    assert pending is not None
    assert steer in pending
    assert followup in pending
    assert pending.index(steer) < pending.index(followup), pending


class TestLeftoverSteerWithQueuedFollowup:
    @pytest.mark.asyncio
    async def test_steer_and_queued_event_both_delivered_steer_first(self):
        runner = _make_runner()
        adapter = _make_adapter()
        event = _make_event("queued follow-up")
        sk = build_session_key(event.source)
        adapter._pending_messages[sk] = event
        result = {"final_response": "done", "pending_steer": "leftover steer"}

        pending_event, pending = await runner._run_agent_drain_pending(
            result, adapter, event.source, sk
        )

        assert pending_event is event
        _assert_steer_leads(pending, "leftover steer", "queued follow-up")

    @pytest.mark.asyncio
    async def test_steer_and_interrupt_message_both_delivered_steer_first(self):
        runner = _make_runner()
        adapter = _make_adapter()
        source = _make_event().source
        sk = build_session_key(source)
        result = {
            "interrupted": True,
            "interrupt_message": "new request",
            "pending_steer": "leftover steer",
        }

        pending_event, pending = await runner._run_agent_drain_pending(
            result, adapter, source, sk
        )

        assert pending_event is None
        _assert_steer_leads(pending, "leftover steer", "new request")


class TestLeftoverSteerAloneAndAbsent:
    @pytest.mark.asyncio
    async def test_steer_alone_is_the_pending_text(self):
        runner = _make_runner()
        adapter = _make_adapter()
        source = _make_event().source
        sk = build_session_key(source)
        result = {"final_response": "done", "pending_steer": "solo steer"}

        pending_event, pending = await runner._run_agent_drain_pending(
            result, adapter, source, sk
        )

        assert pending_event is None
        assert pending == "solo steer"

    @pytest.mark.asyncio
    async def test_no_steer_leaves_interrupt_followup_unchanged(self):
        runner = _make_runner()
        adapter = _make_adapter()
        source = _make_event().source
        sk = build_session_key(source)
        result = {"interrupted": True, "interrupt_message": "new request"}

        pending_event, pending = await runner._run_agent_drain_pending(
            result, adapter, source, sk
        )

        assert pending_event is None
        assert pending == "new request"

    @pytest.mark.asyncio
    async def test_slash_steer_still_discards_the_combined_turn(self):
        """The safety net still sees the steer-led text: a command left in the
        steer slot is discarded exactly as a lone slash steer would be."""
        runner = _make_runner()
        adapter = _make_adapter()
        event = _make_event("queued follow-up")
        sk = build_session_key(event.source)
        adapter._pending_messages[sk] = event
        result = {"final_response": "done", "pending_steer": "/stop"}

        pending_event, pending = await runner._run_agent_drain_pending(
            result, adapter, event.source, sk
        )

        assert pending_event is None
        assert pending is None
