"""Hub handoff provenance: a per-event version is honored only from the
generation the hub actually issued it to, for the event it was issued with.

Regression for the cross-generation duplicate: after the original recipient
detached, a sibling generation could submit the predecessor's stamped
version and the hub routed it, then routed the predecessor's authentic
handoff too — the successor ran the same message twice.
"""

import pytest

from gateway.config import Platform
from gateway.platforms.event import MessageEvent
from gateway.run_drain_queue import deserialize_drain_event, serialize_drain_event
from gateway.session import SessionSource
from plugins.platforms.discord.hub import DiscordSessionRouter
from tests.gateway.test_discord_hub_handoff import _delivery


def _texts(records):
    return [record["event"]["text"] for record in records]


@pytest.mark.asyncio
async def test_only_the_original_recipient_can_hand_off_its_stamped_version():
    router = DiscordSessionRouter()
    received = {"A": [], "B": [], "C": []}
    router.attach("A", _delivery(received, "A"))
    assert await router.route("busy", {
        "session_key": "busy", "event": {"text": "m1", "message_id": "m1"},
    }) == "A"
    stamped = received["A"][0]
    assert stamped["_discord_hub_version"] == 1
    router.attach("B", _delivery(received, "B"))
    router.attach("C", _delivery(received, "C"))
    router.detach("A")

    # B never received v1: replaying A's stamped record is not provenance.
    assert await router.handoff("busy", "B", 1, stamped, event_version=1) is False
    assert received["C"] == []
    # A's authentic handoff still routes, exactly once.
    assert await router.handoff("busy", "A", 1, stamped, event_version=1) is True
    assert _texts(received["C"]) == ["m1"]
    assert received["B"] == []
    assert router.undelivered == []


@pytest.mark.asyncio
async def test_register_only_version_is_never_a_handoff_token():
    """``register`` advances the counter without delivering anything, so no
    event was ever stamped with that version."""
    router = DiscordSessionRouter()
    received = {"A": [], "B": []}
    router.attach("A", _delivery(received, "A"))
    claim = await router.register("busy", "A")
    router.attach("B", _delivery(received, "B"))

    assert await router.handoff(
        "busy", "A", claim["version"],
        {"session_key": "busy", "event": {"text": "local turn"}},
        event_version=claim["version"],
    ) is False
    assert received["B"] == []
    assert router.undelivered == []


@pytest.mark.asyncio
@pytest.mark.parametrize("altered", [
    {"message_id": "m-other"},
    {"text": "a different message"},
])
async def test_altered_identity_cannot_reuse_an_issued_version(altered):
    router = DiscordSessionRouter()
    received = {"A": [], "B": []}
    router.attach("A", _delivery(received, "A"))
    event = {"text": "m1"} if "text" in altered else {"text": "m1", "message_id": "m1"}
    assert await router.route("busy", {"session_key": "busy", "event": event}) == "A"
    stamped = received["A"][0]
    router.attach("B", _delivery(received, "B"))

    forged = dict(stamped, event=dict(stamped["event"], **altered))
    assert await router.handoff("busy", "A", 1, forged, event_version=1) is False
    assert received["B"] == []
    # The authentic event is unaffected by the refused forgery.
    assert await router.handoff("busy", "A", 1, stamped, event_version=1) is True
    assert _texts(received["B"]) == ["m1"]


@pytest.mark.asyncio
async def test_sparse_delivery_matches_its_full_client_reserialization():
    """The client rebuilds a MessageEvent and re-serializes it in full; the
    provenance identity must survive that round trip for both a record with
    a message id and a sparse text-only one."""
    router = DiscordSessionRouter()
    received = {"A": [], "B": []}
    router.attach("A", _delivery(received, "A"))
    source = SessionSource(platform=Platform.DISCORD, chat_id="42", chat_type="dm", user_id="7")
    full = serialize_drain_event("busy", MessageEvent(text="first", source=source, message_id="111"))
    sparse = {"session_key": "busy", "source": full["source"], "event": {"text": "second"}}
    assert await router.route("busy", full) == "A"
    assert await router.route("busy", sparse) == "A"
    router.attach("B", _delivery(received, "B"))

    for delivered in received["A"]:
        _, event = deserialize_drain_event(delivered)
        # The client's full event gains fields the sparse delivery lacked.
        event.message_id = event.message_id or "filled-by-client"
        resent = serialize_drain_event("busy", event)
        assert await router.handoff(
            "busy", "A", 2, resent, event_version=delivered["_discord_hub_version"],
        ) is True
    assert _texts(received["B"]) == ["first", "second"]
    assert router.undelivered == []
