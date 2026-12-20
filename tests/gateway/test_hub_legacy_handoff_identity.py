"""Legacy-client hub handoffs: identity from the original delivery, not a cache.

Clients from before the per-event fence (pre ``c6441bf6550``) send a handoff
with NO ``event_version`` key — only their cached session version. Observed
shape: three Discord messages m1, m2, m3 with identical text are delivered to
predecessor A (cached version 3); after successor B attaches, A hands m2 and
then m3 to B. The m2 handoff moves ownership to B and advances the hub, so
the m3 handoff is refused forever by the equality fence and m3 is lost.

Each record here travels the real path: the hub's inbound handler serializes
the Discord event, the real ``DiscordSessionRouter`` stamps and delivers it,
the old client rebuilds and re-serializes the event, and its handoff params
cross the wire (JSON) into ``DiscordHubServer._dispatch``. Nothing adds a
stamp the old client never sent.
"""

import json
from types import SimpleNamespace

import pytest

from gateway.config import Platform, PlatformConfig
from gateway.platforms.event import MessageEvent
from gateway.run_drain_queue import deserialize_drain_event, serialize_drain_event
from gateway.session import SessionSource
from plugins.platforms.discord.hub import DiscordHubServer
from plugins.platforms.discord.hub_client import DiscordHubClientAdapter
from tests.gateway.test_discord_hub_handoff import _delivery

_VERSION = "_discord_hub_version"
_TRAIL = "_discord_hub_version_handoffs"
_SAME_TEXT = "same words every time"


class _LegacyHub:
    """A real hub server/router pair driven through its inbound and RPC doors."""

    def __init__(self, tmp_path):
        self.server = DiscordHubServer(tmp_path / "hub.sock")
        self.router = self.server._router_for("token")
        self.received = {"A": [], "B": []}
        self._keys = DiscordHubClientAdapter(PlatformConfig(token="fake-token"))
        self._inbound = self.server._make_inbound_handler(self._keys, "token")
        self.source = SessionSource(
            platform=Platform.DISCORD, chat_id="42", chat_type="dm", user_id="7",
        )
        self.session_key = None

    def attach(self, generation):
        self.router.attach(generation, _delivery(self.received, generation))

    async def discord_message(self, message_id=None):
        event = MessageEvent(text=_SAME_TEXT, source=self.source, message_id=message_id)
        self.session_key = self._keys._event_session_key(event)
        await self._inbound(event)
        assert event._gateway_accepted is True

    def cached_version(self, generation):
        """The old client's ``_session_versions`` entry: the last stamp it saw."""
        return self.received[generation][-1][_VERSION]

    async def _rpc(self, generation, method, params):
        client = SimpleNamespace(router=self.router, generation_id=generation)
        wire = json.loads(json.dumps(params, separators=(",", ":")))
        return await self.server._dispatch(client, method, wire)

    async def legacy_handoff(self, generation, delivered, cached_version):
        """Pre-``event_version`` client handoff, byte-for-byte its param shape."""
        session_key, event = deserialize_drain_event(delivered)
        record = serialize_drain_event(session_key, event)
        handoffs = list(delivered.get(_TRAIL) or [])
        if handoffs:
            record[_TRAIL] = handoffs
        params = {
            "session_key": session_key,
            "version": cached_version,
            "record": record,
            "target_pid": None,
        }
        assert "event_version" not in params
        return await self._rpc(generation, "handoff", params)

    async def legacy_unregister(self, generation):
        return await self._rpc(generation, "unregister", {
            "session_key": self.session_key,
            "version": self.cached_version(generation),
        })

    def ids(self, generation):
        return [r["event"].get("message_id") for r in self.received[generation]]


async def _observed_drain_window(hub):
    """m1 → A; B attaches; m2, m3 still route to owner A. A caches version 3."""
    hub.attach("A")
    await hub.discord_message("m1")
    hub.attach("B")
    await hub.discord_message("m2")
    await hub.discord_message("m3")
    assert hub.ids("A") == ["m1", "m2", "m3"]
    assert {r["event"]["text"] for r in hub.received["A"]} == {_SAME_TEXT}
    assert [r[_VERSION] for r in hub.received["A"]] == [1, 2, 3]
    assert hub.cached_version("A") == 3
    return hub.received["A"][1], hub.received["A"][2]


@pytest.mark.asyncio
async def test_legacy_predecessor_hands_both_queued_messages_to_successor(tmp_path):
    hub = _LegacyHub(tmp_path)
    m2, m3 = await _observed_drain_window(hub)

    assert await hub.legacy_handoff("A", m2, 3) is True
    assert hub.router.owner_for(hub.session_key) == "B"
    # A's cache is still 3 while the hub moved on: m3 must not be stranded.
    assert await hub.legacy_handoff("A", m3, 3) is True

    assert hub.ids("B") == ["m2", "m3"]
    assert hub.ids("A") == ["m1", "m2", "m3"]
    assert hub.router.undelivered == []


@pytest.mark.asyncio
async def test_legacy_retry_of_an_accepted_handoff_acks_without_redelivery(tmp_path):
    """The old client's ack was lost after m2 routed; its identical retry
    must be acknowledged, not refused, and B must not see m2 twice."""
    hub = _LegacyHub(tmp_path)
    m2, _ = await _observed_drain_window(hub)

    assert await hub.legacy_handoff("A", m2, 3) is True
    assert await hub.legacy_handoff("A", m2, 3) is True
    assert hub.ids("B") == ["m2"]
    assert hub.router.undelivered == []


@pytest.mark.asyncio
async def test_legacy_retries_ack_once_delivered_across_successor_unregister(tmp_path):
    hub = _LegacyHub(tmp_path)
    m2, m3 = await _observed_drain_window(hub)
    assert await hub.legacy_handoff("A", m2, 3) is True
    assert await hub.legacy_handoff("A", m3, 3) is True

    for delivered in (m2, m3):
        assert await hub.legacy_handoff("A", delivered, 3) is True
    assert hub.ids("B") == ["m2", "m3"]

    # B finishes and its ordinary idle cleanup releases ownership.
    assert await hub.legacy_unregister("B") is True
    assert hub.router.owner_for(hub.session_key) is None

    for delivered in (m2, m3):
        assert await hub.legacy_handoff("A", delivered, 3) is True
    assert hub.ids("B") == ["m2", "m3"]
    assert hub.ids("A") == ["m1", "m2", "m3"]
    assert hub.router.undelivered == []


@pytest.mark.asyncio
async def test_legacy_retry_of_m2_acks_after_successor_unregister(tmp_path):
    """m2 alone: B's ordinary cleanup runs before A's lost-ack retry, with no
    m3 handoff in between to advance or mask the session state."""
    hub = _LegacyHub(tmp_path)
    m2, _ = await _observed_drain_window(hub)
    assert await hub.legacy_handoff("A", m2, 3) is True
    assert hub.ids("B") == ["m2"]

    assert await hub.legacy_unregister("B") is True
    assert hub.router.owner_for(hub.session_key) is None

    assert await hub.legacy_handoff("A", m2, 3) is True
    assert hub.ids("B") == ["m2"]
    assert hub.ids("A") == ["m1", "m2", "m3"]
    assert hub.router.owner_for(hub.session_key) is None
    assert hub.router.undelivered == []


@pytest.mark.asyncio
@pytest.mark.parametrize("cache", [2, 5, 0])
async def test_legacy_cache_conflicting_with_the_delivery_is_refused(tmp_path, cache):
    """Negative control: a cache older than m3's own stamp (2), a counter the
    hub never reached (5) or never issues (0) is a conflict, not staleness."""
    hub = _LegacyHub(tmp_path)
    m2, m3 = await _observed_drain_window(hub)
    assert await hub.legacy_handoff("A", m2, 3) is True

    assert await hub.legacy_handoff("A", m3, cache) is False
    assert hub.ids("B") == ["m2"]
    assert hub.router.undelivered == []
    # The refusal poisoned nothing: the genuine handoff still routes once.
    assert await hub.legacy_handoff("A", m3, 3) is True
    assert hub.ids("B") == ["m2", "m3"]


@pytest.mark.asyncio
async def test_legacy_handoff_at_a_current_cache_routes_once(tmp_path):
    """Positive control: the compatible legacy case keeps working."""
    hub = _LegacyHub(tmp_path)
    hub.attach("A")
    await hub.discord_message("m1")
    hub.attach("B")

    assert await hub.legacy_handoff("A", hub.received["A"][0], hub.cached_version("A")) is True
    assert hub.ids("B") == ["m1"]
    assert hub.ids("A") == ["m1"]
    assert hub.router.owner_for(hub.session_key) == "B"
    assert hub.router.undelivered == []


@pytest.mark.asyncio
@pytest.mark.parametrize("cache", ["predecessor_stale", "own_current"])
async def test_wrong_recipient_cannot_hand_off_a_message_issued_to_another(tmp_path, cache):
    """Negative control: B was never issued m3; presenting A's record is not
    provenance — neither with A's stale cache nor with B's own current one,
    which the equality fence alone would let through back to A."""
    hub = _LegacyHub(tmp_path)
    m2, m3 = await _observed_drain_window(hub)
    assert await hub.legacy_handoff("A", m2, 3) is True

    version = 3 if cache == "predecessor_stale" else hub.cached_version("B")
    assert await hub.legacy_handoff("B", m3, version) is False
    assert hub.ids("B") == ["m2"]
    assert hub.ids("A") == ["m1", "m2", "m3"]
    assert hub.router.owner_for(hub.session_key) == "B"
    assert hub.router.undelivered == []


@pytest.mark.asyncio
async def test_mismatched_message_id_is_refused(tmp_path):
    """Negative control: the right recipient and text, but a message id the
    hub never issued to A."""
    hub = _LegacyHub(tmp_path)
    m2, m3 = await _observed_drain_window(hub)
    assert await hub.legacy_handoff("A", m2, 3) is True

    forged = dict(m3, event=dict(m3["event"], message_id="m-never-issued"))
    assert await hub.legacy_handoff("A", forged, 3) is False
    assert hub.ids("B") == ["m2"]
    assert hub.router.owner_for(hub.session_key) == "B"
    assert hub.router.undelivered == []


@pytest.mark.asyncio
async def test_ambiguous_stale_handoff_without_message_ids_is_refused(tmp_path):
    """Negative control: three identical-text deliveries carry no message id,
    so a stale legacy handoff cannot name which one it is returning."""
    hub = _LegacyHub(tmp_path)
    hub.attach("A")
    await hub.discord_message()
    hub.attach("B")
    await hub.discord_message()
    await hub.discord_message()
    assert hub.ids("A") == [None, None, None]
    assert hub.cached_version("A") == 3
    second, third = hub.received["A"][1], hub.received["A"][2]

    assert await hub.legacy_handoff("A", second, 3) is True
    assert len(hub.received["B"]) == 1

    assert await hub.legacy_handoff("A", third, 3) is False
    assert len(hub.received["B"]) == 1
    assert len(hub.received["A"]) == 3
    assert hub.router.owner_for(hub.session_key) == "B"
    assert hub.router.undelivered == []
