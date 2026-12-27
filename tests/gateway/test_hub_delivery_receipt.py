"""Delivery receipts: an ambiguous hub write is replayed only if never received.

The hub stamps every delivery attempt BEFORE the socket write, because a
failed write or a cancelled drain is ambiguous — the frame may already
have reached the generation. These tests pin the two resolutions of that
ambiguity at router level (the socket-level cross-generation replay is
pinned by tests/gateway/test_hub_handoff_cancellation.py and
test_hub_prewrite_replay.py):

- a client's delivery receipt drops the retained copy, exactly once per
  stamped version, only for the generation the stamp was issued to —
  including when ledger capacity already evicted that version's stamp
  (refusal there must not drop any retained copy);
- a handback of the ambiguous copy drops it too, and the re-route's own
  retention (no eligible generation) is the event's one live copy;
- the client half emits its delivery_receipt RPC only for an event its
  gateway actually admitted.
"""

import asyncio
from unittest.mock import AsyncMock

import pytest

from gateway.config import Platform, PlatformConfig
from gateway.generations_receipts import event_identity
from gateway.platforms.event import MessageEvent
from gateway.run_drain_queue import serialize_drain_event
from gateway.session import SessionSource
from plugins.platforms.discord.hub import DiscordSessionRouter
from plugins.platforms.discord.hub_client import DiscordHubClientAdapter
from tests.gateway.test_discord_hub_handoff import _delivery

M1 = {"session_key": "busy", "event": {"text": "m1", "message_id": "m1"}}
M2 = {"session_key": "busy", "event": {"text": "m2", "message_id": "m2"}}
M3 = {"session_key": "busy", "event": {"text": "m3", "message_id": "m3"}}


def _flaky():
    """Delivery that records the stamped frame, then reports failure."""
    captured = []

    async def deliver(session_key, record):
        captured.append(record)
        raise asyncio.CancelledError

    return deliver, captured


async def _ambiguous_route(router):
    """Route m1 to A with a write that fails after the frame was captured."""
    deliver, captured = _flaky()
    router.attach("A", deliver)
    assert await router.route("busy", dict(M1)) is None
    assert len(captured) == 1 and captured[0]["_discord_hub_version"] == 1
    assert len(router.undelivered) == 1
    return captured[0]


@pytest.mark.asyncio
async def test_receipt_drops_the_retained_copy_exactly_once():
    router = DiscordSessionRouter()
    received = {"B": []}
    await _ambiguous_route(router)

    assert await router.confirm_delivery("busy", "A", 1) is True
    assert router.undelivered == []
    # A replayed receipt confirms nothing more and purges nothing more.
    assert await router.confirm_delivery("busy", "A", 1) is False

    router.attach("B", _delivery(received, "B"))
    assert await router.replay_undelivered() == 0
    assert received["B"] == []


@pytest.mark.asyncio
async def test_unknown_or_foreign_receipt_purges_nothing():
    router = DiscordSessionRouter()
    received = {"B": []}
    await _ambiguous_route(router)

    # A version the hub never stamped is not proof of ownership.
    assert await router.confirm_delivery("busy", "A", 99) is False
    # Another generation cannot confirm A's stamp.
    assert await router.confirm_delivery("busy", "B", 1) is False
    assert len(router.undelivered) == 1

    assert await router.confirm_delivery("busy", "A", 1) is True
    assert router.undelivered == []


@pytest.mark.asyncio
async def test_one_receipt_purges_one_of_two_retained_copies():
    """Two ambiguous writes of the same event: one receipt confirms one."""
    router = DiscordSessionRouter()
    received = {"B": []}
    deliver, captured = _flaky()
    router.attach("A", deliver)
    assert await router.route("busy", dict(M1)) is None
    assert await router.route("busy", dict(M1)) is None
    assert [record["_discord_hub_version"] for record in captured] == [1, 2]
    assert len(router.undelivered) == 2

    assert await router.confirm_delivery("busy", "A", 1) is True
    assert len(router.undelivered) == 1

    router.attach("B", _delivery(received, "B"))
    assert await router.replay_undelivered() == 1
    assert [record["event"]["text"] for record in received["B"]] == ["m1"]
    assert router.undelivered == []


@pytest.mark.asyncio
async def test_handback_of_ambiguous_copy_purges_it_and_routes_onward():
    router = DiscordSessionRouter()
    received = {"B": []}
    stamped = await _ambiguous_route(router)

    router.attach("B", _delivery(received, "B"))
    assert await router.handoff("busy", "A", 1, stamped, event_version=1) is True
    assert [record["event"]["text"] for record in received["B"]] == ["m1"]
    assert router.undelivered == []

    # The receipt that arrives after the consume is unknown and harmless.
    assert await router.confirm_delivery("busy", "A", 1) is False
    assert await router.replay_undelivered() == 0
    assert [record["event"]["text"] for record in received["B"]] == ["m1"]


@pytest.mark.asyncio
async def test_handback_retains_only_the_handed_copy_without_a_successor():
    """No eligible generation: the handed record is the event's one live copy."""
    router = DiscordSessionRouter()
    received = {"B": []}
    stamped = await _ambiguous_route(router)

    assert await router.handoff("busy", "A", 1, stamped, event_version=1) is True
    assert len(router.undelivered) == 1
    retained = router.undelivered[0]
    assert retained["_discord_hub_version_handoffs"] == ["A"]
    assert event_identity(retained) == ("message_id", "m1")

    # The retained handed copy still replays exactly once to a successor.
    router.attach("B", _delivery(received, "B"))
    assert await router.replay_undelivered() == 1
    assert [record["event"]["text"] for record in received["B"]] == ["m1"]
    assert router.undelivered == []


@pytest.fixture
def tiny_ledger(monkeypatch):
    """Shrink the router's receipt ledger so eviction is cheap to reach."""
    monkeypatch.setattr(
        "plugins.platforms.discord.hub._LEDGER_CAPACITY_PER_SESSION", 2)


@pytest.mark.asyncio
async def test_evicted_stamp_refuses_the_receipt_and_retains_every_copy(tiny_ledger):
    """Capacity evicts ledger stamps; it must never drop a retained event.

    The shared Go/Python ledger table pins the eviction refusal at ledger
    level; here the refusal goes through the router and its _undelivered
    store, proving retain-and-replay survives a stamp the ledger forgot.
    """
    router = DiscordSessionRouter()
    received = {"B": []}
    deliver, captured = _flaky()
    router.attach("A", deliver)
    for record in (M1, M2, M3):
        assert await router.route("busy", dict(record)) is None
    # Capacity 2: stamping m2 and m3 evicted the version-1 stamp of m1.
    assert [record["_discord_hub_version"] for record in captured] == [1, 2, 3]
    assert [r["event"]["text"] for r in router.undelivered] == ["m1", "m2", "m3"]

    # A receipt for the evicted stamp is unknown: refused, and purges nothing.
    assert await router.confirm_delivery("busy", "A", 1) is False
    assert [r["event"]["text"] for r in router.undelivered] == ["m1", "m2", "m3"]

    # Retain-and-replay is intact: every retained event reaches a successor once.
    router.attach("B", _delivery(received, "B"))
    assert await router.replay_undelivered() == 3
    assert [r["event"]["text"] for r in received["B"]] == ["m1", "m2", "m3"]
    assert router.undelivered == []


def _hub_frame(adapter, text):
    """A real serialized event as the hub stamps it on the wire (version 1)."""
    source = SessionSource(
        platform=Platform.DISCORD, chat_id="42", chat_type="dm", user_id="7")
    event = MessageEvent(text=text, source=source, message_id=text)
    session_key = adapter._event_session_key(event)
    record = serialize_drain_event(session_key, event)
    record["_discord_hub_version"] = 1
    return session_key, record


@pytest.mark.asyncio
async def test_unaccepted_hub_event_sends_no_delivery_receipt():
    """Admission is the receipt: an event the gateway did not take must not
    tell the hub to drop the copy it retained of the ambiguous write."""
    adapter = DiscordHubClientAdapter(
        PlatformConfig(token="fake-token", typing_indicator=False))
    calls = []

    async def rpc(method, params=None):
        calls.append((method, params))

    adapter._call = rpc
    adapter.handle_message = AsyncMock()  # admission leaves _gateway_accepted False
    session_key, record = _hub_frame(adapter, "m1")

    await adapter._receive_event({"session_key": session_key, "record": record})

    assert adapter.handle_message.await_count == 1
    refused = adapter.handle_message.await_args.args[0]
    assert refused._gateway_accepted is False
    assert refused._hub_version == 1  # the frame was fully processed
    assert calls == []

    # Control: the same frame, admitted, sends exactly one receipt.
    async def admit(admitted):
        admitted._gateway_accepted = True

    adapter.handle_message = AsyncMock(side_effect=admit)
    session_key, record = _hub_frame(adapter, "m1")
    await adapter._receive_event({"session_key": session_key, "record": record})
    assert calls == [
        ("delivery_receipt", {"session_key": session_key, "version": 1})]
