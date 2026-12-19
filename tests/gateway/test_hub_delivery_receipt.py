"""Delivery receipts: an ambiguous hub write is replayed only if never received.

The hub stamps every delivery attempt BEFORE the socket write, because a
failed write or a cancelled drain is ambiguous — the frame may already
have reached the generation. These tests pin the two resolutions of that
ambiguity at router level (the socket-level cross-generation replay is
pinned by tests/gateway/test_hub_handoff_cancellation.py and
test_hub_prewrite_replay.py):

- a client's delivery receipt drops the retained copy, exactly once per
  stamped version, only for the generation the stamp was issued to;
- a handback of the ambiguous copy drops it too, and the re-route's own
  retention (no eligible generation) is the event's one live copy.
"""

import asyncio

import pytest

from plugins.platforms.discord.hub import DiscordSessionRouter
from tests.gateway.test_discord_hub_handoff import _delivery

M1 = {"session_key": "busy", "event": {"text": "m1", "message_id": "m1"}}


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
    assert router._event_identity(retained) == ("message_id", "m1")

    # The retained handed copy still replays exactly once to a successor.
    router.attach("B", _delivery(received, "B"))
    assert await router.replay_undelivered() == 1
    assert [record["event"]["text"] for record in received["B"]] == ["m1"]
    assert router.undelivered == []
