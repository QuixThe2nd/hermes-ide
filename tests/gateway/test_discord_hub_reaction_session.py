"""Regression tests: hub reaction RPCs must ride the adapter's CURRENT client session.

The hub caches inbound ``discord.Message`` objects in ``_raw_messages`` so a
gateway generation can add/remove processing reactions over the RPC lane.
``message.add_reaction`` binds ``message._state.http`` — the aiohttp session
of the client that RECEIVED the message. When the hub evicts a fatally-failed
adapter and reconnects a fresh ``commands.Bot`` (new aiohttp session), every
cached message keeps the OLD, closed session, and the next reaction RPC dies
with ``RuntimeError('Session is closed')`` (errors.log, 9 Dec 2026: five such
failures, each beside a delivered inbound notice).

The reaction branch of ``DiscordHubServer._adapter_rpc`` therefore issues the
HTTP call against the adapter's LIVE client session
(``adapter._client._connection.http``), selecting the route and arguments
exactly the way ``discord.Message.add_reaction`` / ``remove_reaction`` do in
discord.py 2.7.1. These tests pin that contract with genuine library objects.
"""

import asyncio
import json
from collections import OrderedDict
from pathlib import Path
from types import SimpleNamespace

import pytest

import sys

# tests/gateway/conftest.py installs a permissive discord MOCK at collection
# time. This module needs the genuine discord.py 2.7.1 library — the point of
# these tests is exercising real Message.add_reaction / convert_emoji_reaction
# behaviour — so it evicts the mock and imports the real package. The eviction
# must fire ONLY when the registered module is the mock (MagicMock has no
# __file__, the same check conftest._ensure_discord_mock uses): in a shared
# pytest process a sibling file may already have performed the swap, and
# evicting the real package would import a SECOND copy whose
# Emoji/Reaction/PartialEmoji classes fail the first copy's isinstance checks
# in convert_emoji_reaction (TypeError: emoji argument must be str, Emoji, or
# Reaction).
_cached_discord = sys.modules.get("discord")
if _cached_discord is not None and not hasattr(_cached_discord, "__file__"):
    for _cached_name in [name for name in sys.modules
                         if name == "discord" or name.startswith("discord.")]:
        sys.modules.pop(_cached_name)

import discord


from plugins.platforms.discord.hub import DiscordHubServer, _PROCESSING_REACTION_EMOJI

_REPO = Path(__file__).resolve().parents[2]
_CASES_TABLE = _REPO / "internal" / "hubreactionsession" / "testdata" / "cases.json"

_SELF_ID = 9001
_OTHER_MEMBER_ID = 7331
_CHANNEL_ID = 5511
_MESSAGE_ID = 8822
_TOKEN_KEY = "tk-live"


def run(coro):
    return asyncio.run(coro)
from plugins.platforms.discord.hub import (
    DiscordHubServer,
    _MAX_TRACKED_PROCESSING_REACTIONS,
    _PROCESSING_REACTION_EMOJI,
)

class ClosedSessionHTTP:
    """Stands in for the aiohttp session of a disconnected discord.py client.

    Every route raises exactly what the dead session raised in production.
    """

    def __init__(self):
        self.attempted = []

    def _dead(self, route, args):
        self.attempted.append((route, args))
        raise RuntimeError("Session is closed")

    async def add_reaction(self, *args):
        self._dead("add_reaction", args)

    async def remove_own_reaction(self, *args):
        self._dead("remove_own_reaction", args)

    async def remove_reaction(self, *args):
        self._dead("remove_reaction", args)


class RecordingHTTP:
    """Records live-session reaction calls as (route, args) tuples."""

    def __init__(self):
        self.calls = []

    async def add_reaction(self, *args):
        self.calls.append(("add_reaction", args))

    async def remove_own_reaction(self, *args):
        self.calls.append(("remove_own_reaction", args))

    async def remove_reaction(self, *args):
        self.calls.append(("remove_reaction", args))


def _real_message(channel_id, message_id, http, self_id=_SELF_ID):
    """A genuine discord.Message carrying only what the reaction paths touch.

    Built the way the production probe did: ``object.__new__`` with ``_state``,
    ``id`` and ``channel`` set, so real library code (not a mock) runs.
    """
    message = object.__new__(discord.Message)
    message._state = SimpleNamespace(http=http, self_id=self_id)
    message.id = message_id
    message.channel = SimpleNamespace(id=channel_id)
    return message


def _make_server(tmp_path):
    return DiscordHubServer(tmp_path / "hub.sock")


def _make_client_stub():
    return SimpleNamespace(processing_reactions=OrderedDict())


def _attach_adapter(server, live_http, user_id=_SELF_ID, self_id=_SELF_ID):
    """An adapter whose CURRENT client carries a live http session."""
    adapter = SimpleNamespace(
        _client=SimpleNamespace(
            user=SimpleNamespace(id=user_id),
            _connection=SimpleNamespace(http=live_http, self_id=self_id),
        )
    )
    server._adapters[_TOKEN_KEY] = adapter
    return adapter


def _cache_message(server, message, message_id=_MESSAGE_ID):
    server._raw_messages[f"{_TOKEN_KEY}:{message_id}"] = message


def _rpc(server, client, method, emoji, message_id=_MESSAGE_ID):
    return server._adapter_rpc(
        client,
        {
            "token_key": _TOKEN_KEY,
            "method": method,
            "message_id": str(message_id),
            "emoji": emoji,
        },
    )


def test_add_reaction_uses_live_session_when_cached_message_session_is_closed(tmp_path):
    server = _make_server(tmp_path)
    live_http = RecordingHTTP()
    closed_http = ClosedSessionHTTP()
    _attach_adapter(server, live_http)
    _cache_message(server, _real_message(_CHANNEL_ID, _MESSAGE_ID, closed_http))
    client = _make_client_stub()

    result = run(_rpc(server, client, "add_reaction", "👀"))

    assert result is True
    assert live_http.calls == [("add_reaction", (_CHANNEL_ID, _MESSAGE_ID, "👀"))]
    assert closed_http.attempted == []


def test_remove_own_reaction_uses_remove_own_route_on_live_session(tmp_path):
    server = _make_server(tmp_path)
    live_http = RecordingHTTP()
    closed_http = ClosedSessionHTTP()
    # member == the client's own user -> remove_own_reaction, mirroring the
    # library's member.id == state.self_id comparison.
    _attach_adapter(server, live_http, user_id=_SELF_ID, self_id=_SELF_ID)
    _cache_message(server, _real_message(_CHANNEL_ID, _MESSAGE_ID, closed_http))
    client = _make_client_stub()

    result = run(_rpc(server, client, "remove_reaction", "👀"))

    assert result is True
    assert live_http.calls == [("remove_own_reaction", (_CHANNEL_ID, _MESSAGE_ID, "👀"))]
    assert closed_http.attempted == []


def test_remove_reaction_for_other_member_uses_member_route(tmp_path):
    server = _make_server(tmp_path)
    live_http = RecordingHTTP()
    closed_http = ClosedSessionHTTP()
    # member is NOT the client's own user -> the library's else-branch
    # remove_reaction(channel_id, message_id, emoji, member_id).
    _attach_adapter(server, live_http, user_id=_OTHER_MEMBER_ID, self_id=_SELF_ID)
    _cache_message(server, _real_message(_CHANNEL_ID, _MESSAGE_ID, closed_http))
    client = _make_client_stub()

    result = run(_rpc(server, client, "remove_reaction", "🔥"))

    assert result is True
    assert live_http.calls == [
        ("remove_reaction", (_CHANNEL_ID, _MESSAGE_ID, "🔥", _OTHER_MEMBER_ID))
    ]
    assert closed_http.attempted == []


def test_live_session_call_is_identical_to_the_library_call(tmp_path):
    """Healthy-session control: the hub path and the library's own
    Message.add_reaction / remove_reaction must record the same route and
    arguments against the same http handle."""
    library_http = RecordingHTTP()
    hub_http = RecordingHTTP()
    server = _make_server(tmp_path)
    _attach_adapter(server, hub_http)
    client = _make_client_stub()

    library_message = _real_message(_CHANNEL_ID, _MESSAGE_ID, library_http)
    hub_message = _real_message(_CHANNEL_ID, _MESSAGE_ID, ClosedSessionHTTP())
    _cache_message(server, hub_message)

    run(library_message.add_reaction("👀"))
    run(_rpc(server, client, "add_reaction", "👀"))
    assert hub_http.calls == library_http.calls

    own_user = SimpleNamespace(id=_SELF_ID)
    run(library_message.remove_reaction("👀", own_user))
    run(_rpc(server, client, "remove_reaction", "👀"))
    assert hub_http.calls == library_http.calls

    other_user = SimpleNamespace(id=_OTHER_MEMBER_ID)
    run(library_message.remove_reaction("🔥", other_user))
    # The hub's remove member is always adapter._client.user; re-point it at
    # the other member so both sides compare against the same member.id.
    _attach_adapter(server, hub_http, user_id=_OTHER_MEMBER_ID, self_id=_SELF_ID)
    run(_rpc(server, client, "remove_reaction", "🔥"))
    assert hub_http.calls == library_http.calls


def test_missing_cached_message_returns_false_without_http(tmp_path):
    server = _make_server(tmp_path)
    live_http = RecordingHTTP()
    _attach_adapter(server, live_http)
    client = _make_client_stub()

    assert run(_rpc(server, client, "add_reaction", "👀")) is False
    assert run(_rpc(server, client, "remove_reaction", "👀")) is False
    assert live_http.calls == []


def test_processing_reaction_bookkeeping_unchanged(tmp_path):
    server = _make_server(tmp_path)
    live_http = RecordingHTTP()
    _attach_adapter(server, live_http)
    _cache_message(server, _real_message(_CHANNEL_ID, _MESSAGE_ID, ClosedSessionHTTP()))
    client = _make_client_stub()
    raw_key = f"{_TOKEN_KEY}:{_MESSAGE_ID}"

    run(_rpc(server, client, "add_reaction", _PROCESSING_REACTION_EMOJI))
    assert raw_key in client.processing_reactions

    run(_rpc(server, client, "remove_reaction", _PROCESSING_REACTION_EMOJI))
    assert raw_key not in client.processing_reactions

    run(_rpc(server, client, "add_reaction", "🔥"))
    assert raw_key not in client.processing_reactions


def test_invalid_emoji_raises_type_error_like_the_library(tmp_path):
    server = _make_server(tmp_path)
    live_http = RecordingHTTP()
    _attach_adapter(server, live_http)
    _cache_message(server, _real_message(_CHANNEL_ID, _MESSAGE_ID, ClosedSessionHTTP()))
    client = _make_client_stub()

    with pytest.raises(TypeError):
        run(_rpc(server, client, "add_reaction", 123))
    assert live_http.calls == []


def _build_emoji(spec):
    kind = spec["kind"]
    if kind == "string":
        return spec["raw"]
    if kind == "emoji":
        emoji = object.__new__(discord.Emoji)
        emoji.name = spec["name"]
        emoji.id = int(spec["id"])
        return emoji
    if kind == "invalid":
        return 123
    if kind == "partial_emoji":
        return discord.PartialEmoji(
            name=spec["name"], id=int(spec["id"]) if spec.get("id") else None
        )
    if kind == "reaction":
        reaction = object.__new__(discord.Reaction)
        reaction.emoji = _build_emoji(spec["emoji"])
        return reaction
    raise AssertionError(f"unknown shared-table emoji kind: {kind}")


def _shared_cases():
    return json.loads(_CASES_TABLE.read_text(encoding="utf-8"))["cases"]



def test_shared_table_constants_match_hub_module():
    """The shared table's constants are the hub module's own — both twins pin them."""
    table = json.loads(_CASES_TABLE.read_text(encoding="utf-8"))
    assert table["constants"]["processing_emoji"] == _PROCESSING_REACTION_EMOJI
    assert table["constants"]["max_tracked_processing_reactions"] == (
        _MAX_TRACKED_PROCESSING_REACTIONS
    )


@pytest.mark.parametrize("case", _shared_cases(), ids=lambda c: c["name"])
def test_production_reaction_path_matches_shared_case_table(case, tmp_path):
    """The production ``_adapter_rpc`` reaction branch and the Go twin
    (internal/hubreactionsession) read the SAME case table: for every case
    the hub must select exactly the route and ordered arguments the table
    names, against the LIVE session even when the cached message's session
    is closed (the table's ``uses_live_session`` invariant)."""
    server = _make_server(tmp_path)
    live_http = RecordingHTTP()
    client = _make_client_stub()
    expect = case["expect"]

    _attach_adapter(
        server,
        live_http,
        user_id=int(case["member_id"]),
        self_id=int(case["self_id"]),
    )

    emoji = _build_emoji(case["emoji"])
    message_id = int(case["message_id"])
    closed_http = None
    if case["message_cached"]:
        closed_http = ClosedSessionHTTP()
        _cache_message(
            server, _real_message(int(case["channel_id"]), message_id, closed_http),
            message_id=message_id,
        )

    if expect.get("error"):
        with pytest.raises(TypeError):
            run(_rpc(server, client, case["method"], emoji, message_id=message_id))
        assert live_http.calls == []
        return

    result = run(_rpc(server, client, case["method"], emoji, message_id=message_id))
    assert result is expect["result"]
    if not expect["proceed"]:
        assert live_http.calls == []
        return
    assert expect["uses_live_session"] is True
    assert closed_http is not None and closed_http.attempted == []

    assert len(live_http.calls) == 1
    route, args = live_http.calls[0]
    assert route == expect["route"]
    assert [str(arg) for arg in args] == expect["args"]
