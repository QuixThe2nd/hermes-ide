"""Transport-owner lifecycle for restart/shutdown comeback markers.

Routing a message to another runtime never changes which bot owns delivery
(gateway/AGENTS.md § Profile scope): the receiving bot — the canonical
transport owner — must survive the process boundary. These tests pin the
durable-marker side of that contract with synthetic markers and fake
transports only:

- ``.restart_notify.json`` persists the receiving bot (``transport_profile``)
  alongside the runtime profile; the comeback notice resolves delivery
  through it and fails closed (never borrows the default bot) when that bot
  is disconnected. Markers written before the field existed keep their
  legacy resolution.
- ``.shutdown_notify.json`` deduplicates warned targets per transport owner,
  warns through the receiving bot, persists the owner, and the ♻️ comeback
  resolves through it with the same fail-closed rule.
"""

import json
from collections import OrderedDict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import gateway.run as gateway_run
from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms.base import BasePlatformAdapter, SendResult
from gateway.profile_routing import parse_profile_routes
from gateway.restart import _restart_notify_payload
from gateway.session_identity import resolve_identity
from gateway.run import GatewayRunner


class _OwnerAdapter(BasePlatformAdapter):
    """Fake transport recording every send; connect/disconnect are no-ops."""

    def __init__(self, platform: Platform, label: str):
        super().__init__(PlatformConfig(enabled=True, token="***"), platform)
        self.label = label
        self.sends: list = []

    async def connect(self, *, is_reconnect: bool = False):
        return True

    async def disconnect(self):
        return None

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        self.sends.append((chat_id, content, metadata))
        return SendResult(success=True, message_id="m-1")

    async def send_typing(self, chat_id, metadata=None):
        return None

    async def get_chat_info(self, chat_id):
        return {"id": chat_id}


@pytest.fixture
def mux(tmp_path, monkeypatch):
    """Multiplex runner with two bots: PRIMARY (default profile) and TEAM_B
    (separately owned secondary), plus a shared-bot satellite profile ops."""
    home = tmp_path / "hh"
    for name in ("ops", "team_b"):
        (home / "profiles" / name).mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(gateway_run, "_hermes_home", home)
    monkeypatch.setattr(
        "gateway.drain_control.drain_notification_suppressed", lambda: False
    )

    runner = object.__new__(GatewayRunner)
    runner.config = GatewayConfig(multiplex_profiles=True)
    runner.config.platforms = {Platform.DISCORD: PlatformConfig(enabled=True, extra={})}
    runner.config.profile_routes = parse_profile_routes([
        # shared credential → satellite
        {"name": "ops-dm", "platform": "discord", "profile": "ops", "chat_id": "72719239"},
        # shared credential → a profile that owns its own bot
        {"name": "team-b-via-shared", "platform": "discord", "profile": "team_b", "chat_id": "555"},
        # secondary-owned transport → default runtime
        {"name": "default-via-team-b", "platform": "discord", "profile": "default",
         "chat_id": "999", "bot_profile": "team_b"},
    ])
    runner._primary_profile_name = "default"
    primary = _OwnerAdapter(Platform.DISCORD, "PRIMARY")
    team_b = _OwnerAdapter(Platform.DISCORD, "TEAM_B")
    team_b.set_owner_profile("team_b")
    for adapter in (primary, team_b):
        adapter.gateway_runner = runner
    runner.adapters = {Platform.DISCORD: primary}
    runner._profile_adapters = {"team_b": {Platform.DISCORD: team_b}, "ops": {}}
    runner._running_agents = OrderedDict()
    runner._session_sources = OrderedDict()
    runner._restart_requested = False
    runner._restart_command_source = None
    runner._overlap_successor_pending = False
    runner.session_store = MagicMock()
    runner.session_store._entries = {}

    served = [
        ("default", home),
        ("ops", home / "profiles" / "ops"),
        ("team_b", home / "profiles" / "team_b"),
    ]
    rig = SimpleNamespace(runner=runner, primary=primary, team_b=team_b, home=home)
    with patch("hermes_cli.profiles.profiles_to_serve", return_value=served), \
            patch("hermes_cli.profiles.get_profile_dir",
                  side_effect=lambda n: home if n == "default" else home / "profiles" / n), \
            patch("hermes_cli.profiles.profile_exists", return_value=True):
        yield rig


def _live(rig, adapter, chat_id, **resolve_kwargs):
    """A source with live provenance: built by the receiving adapter, identity pinned."""
    source = adapter.build_source(chat_id=chat_id, chat_type="dm", user_id=chat_id)
    identity = resolve_identity(source, runner=rig.runner, **resolve_kwargs)
    return source, identity


def _write_restart_marker(home: Path, payload: dict) -> Path:
    marker = home / ".restart_notify.json"
    marker.write_text(json.dumps(payload), encoding="utf-8")
    return marker


def _write_shutdown_marker(home: Path, targets: list) -> Path:
    marker = home / ".shutdown_notify.json"
    marker.write_text(
        json.dumps({"requested_at": 1.0, "targets": targets}), encoding="utf-8"
    )
    return marker


# ── .restart_notify.json: persist + resolve the canonical transport owner ──


def test_restart_payload_persists_receiving_bot_for_routed_runtime(mux):
    """The marker carries the receiving bot next to the runtime profile: a routed
    runtime never silently re-homes the comeback notice onto its own bot."""
    # shared credential → profile that owns its own bot: receiving bot is PRIMARY
    source, identity = _live(mux, mux.primary, "555")
    assert (identity.transport_profile, identity.runtime_profile) == ("default", "team_b")
    data = _restart_notify_payload(source, "m1")
    assert data["transport_profile"] == "default"
    assert data["profile"] == "team_b"  # runtime lane, kept for session resume

    # secondary-owned transport → default runtime: receiving bot is TEAM_B
    inverse, inverse_id = _live(mux, mux.team_b, "999", transport_profile="team_b")
    assert inverse_id.transport_profile == "team_b"
    data = _restart_notify_payload(inverse, None)
    assert data["transport_profile"] == "team_b"


def test_restart_payload_survives_marker_rebuild(mux):
    """A forwarded restart rebuilds the requester source from the marker dict; the
    transport owner must survive that round-trip or the newest generation re-writes
    a marker that has silently lost it."""
    data = {
        "platform": "discord",
        "chat_id": "999",
        "chat_type": "dm",
        "profile": "default",
        "transport_profile": "team_b",
    }
    source = GatewayRunner._source_from_restart_notify_payload(data)
    payload = _restart_notify_payload(source, None)
    assert payload["transport_profile"] == "team_b"
    assert payload["profile"] == "default"


@pytest.mark.asyncio
async def test_restart_comeback_delivers_through_persisted_owner(mux):
    """A marker written by the receiving bot resolves delivery through that bot —
    here the PRIMARY bot, even though the runtime profile owns its own bot."""
    _write_restart_marker(mux.home, {
        "platform": "discord",
        "chat_id": "555",
        "chat_type": "dm",
        "profile": "team_b",
        "transport_profile": "default",
    })

    await mux.runner._send_restart_notification()

    assert [send[0] for send in mux.primary.sends] == ["555"]
    assert mux.team_b.sends == []


@pytest.mark.asyncio
async def test_restart_comeback_owner_disconnected_fails_closed(mux):
    """The persisted owner's bot is offline (queued for reconnect): the courtesy
    notice is skipped rather than borrowed out of the default profile's bot."""
    _write_restart_marker(mux.home, {
        "platform": "discord",
        "chat_id": "999",
        "chat_type": "dm",
        "profile": "default",
        "transport_profile": "team_b",
    })
    mux.runner._profile_adapters = {"team_b": {}}
    mux.runner._profile_failed_platforms = {"team_b": {Platform.DISCORD: {}}}

    await mux.runner._send_restart_notification()

    assert mux.primary.sends == []
    assert mux.team_b.sends == []


@pytest.mark.asyncio
async def test_restart_comeback_legacy_marker_keeps_runtime_resolution(mux):
    """Markers written before ``transport_profile`` existed keep their legacy
    resolution: a shared-bot satellite's runtime profile still drains through the
    primary (receiving) bot."""
    _write_restart_marker(mux.home, {
        "platform": "discord",
        "chat_id": "72719239",
        "chat_type": "dm",
        "profile": "ops",
    })

    await mux.runner._send_restart_notification()

    assert [send[0] for send in mux.primary.sends] == ["72719239"]
    assert mux.team_b.sends == []


# ── .shutdown_notify.json: owner-aware warn, dedup, persist, comeback ────────


def _session_entry(source, identity):
    return SimpleNamespace(
        origin=source,
        transport_profile=identity.transport_profile,
        suspended=False,
    )


def _running_session(rig, adapter, chat_id, **resolve_kwargs):
    """Register a live session on the runner; returns (source, identity, key)."""
    source, identity = _live(rig, adapter, chat_id, **resolve_kwargs)
    key = rig.runner._session_key_for_source(source)
    rig.runner._running_agents[key] = object()
    rig.runner.session_store._entries[key] = _session_entry(source, identity)
    return source, identity, key


@pytest.mark.asyncio
async def test_shutdown_warning_dedup_distinguishes_transport_owners(mux):
    """Same platform+chat on two different bots are two different delivery targets:
    each bot warns its own chat, and both comeback entries are persisted."""
    _running_session(mux, mux.primary, "same-chat")
    _running_session(mux, mux.team_b, "same-chat", transport_profile="team_b")

    await mux.runner._notify_active_sessions_of_shutdown()

    assert [send[0] for send in mux.primary.sends] == ["same-chat"]
    assert [send[0] for send in mux.team_b.sends] == ["same-chat"]

    data = json.loads((mux.home / ".shutdown_notify.json").read_text(encoding="utf-8"))
    owners = sorted(
        (t["chat_id"], t.get("transport_profile")) for t in data["targets"]
    )
    assert owners == [("same-chat", "default"), ("same-chat", "team_b")]


@pytest.mark.asyncio
async def test_shutdown_warning_routed_runtime_warns_via_receiving_bot(mux):
    """Shared credential routed to a profile with its own bot: the ⚠️ still leaves
    through the bot that received the traffic (PRIMARY), and the marker records it."""
    _running_session(mux, mux.primary, "555")

    await mux.runner._notify_active_sessions_of_shutdown()

    assert [send[0] for send in mux.primary.sends] == ["555"]
    assert mux.team_b.sends == []
    data = json.loads((mux.home / ".shutdown_notify.json").read_text(encoding="utf-8"))
    assert data["targets"][0]["transport_profile"] == "default"


@pytest.mark.asyncio
async def test_shutdown_warning_secondary_owned_bot_warns_via_owning_bot(mux):
    """Secondary-owned transport routed to the default runtime: the ⚠️ leaves
    through TEAM_B's bot, never the default profile's bot."""
    _running_session(mux, mux.team_b, "999", transport_profile="team_b")

    await mux.runner._notify_active_sessions_of_shutdown()

    assert [send[0] for send in mux.team_b.sends] == ["999"]
    assert mux.primary.sends == []
    data = json.loads((mux.home / ".shutdown_notify.json").read_text(encoding="utf-8"))
    assert data["targets"][0]["transport_profile"] == "team_b"


@pytest.mark.asyncio
async def test_shutdown_comeback_resolves_each_persisted_owner(mux):
    """Positive controls: the comeback notice for a primary-owned target leaves
    through PRIMARY; a separately owned secondary target through TEAM_B; a legacy
    marker row without the field keeps the primary (default) resolution."""
    _write_shutdown_marker(mux.home, [
        {"platform": "discord", "chat_id": "c-primary", "chat_type": "dm",
         "transport_profile": "default"},
        {"platform": "discord", "chat_id": "c-team-b", "chat_type": "dm",
         "transport_profile": "team_b"},
        {"platform": "discord", "chat_id": "c-legacy", "chat_type": "dm"},
    ])

    delivered = await mux.runner._send_shutdown_comeback_notifications()

    assert [send[0] for send in mux.primary.sends] == ["c-primary", "c-legacy"]
    assert [send[0] for send in mux.team_b.sends] == ["c-team-b"]
    assert delivered == {
        ("discord", "c-primary", None),
        ("discord", "c-team-b", None),
        ("discord", "c-legacy", None),
    }
    assert not (mux.home / ".shutdown_notify.json").exists()


@pytest.mark.asyncio
async def test_shutdown_comeback_owner_disconnected_fails_closed(mux):
    """A comeback target whose owning bot is offline (queued for reconnect) is
    skipped; the default bot is never borrowed for another profile's chat."""
    _write_shutdown_marker(mux.home, [
        {"platform": "discord", "chat_id": "c-team-b", "chat_type": "dm",
         "transport_profile": "team_b"},
        {"platform": "discord", "chat_id": "c-legacy", "chat_type": "dm"},
    ])
    mux.runner._profile_adapters = {"team_b": {}}
    mux.runner._profile_failed_platforms = {"team_b": {Platform.DISCORD: {}}}

    delivered = await mux.runner._send_shutdown_comeback_notifications()

    assert mux.team_b.sends == []
    # Only the legacy (primary-owned) row is delivered; no borrowed send either.
    assert [send[0] for send in mux.primary.sends] == ["c-legacy"]
    assert delivered == {("discord", "c-legacy", None)}
    assert not (mux.home / ".shutdown_notify.json").exists()
