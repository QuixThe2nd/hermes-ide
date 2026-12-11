"""Hub-side cleanup of processing 👀 reactions when a gateway generation detaches."""

import asyncio
import sys
from collections import OrderedDict
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

# tests/gateway/conftest.py installs a permissive discord MOCK at collection
# time; hub.py's reaction route selection imports the REAL
# discord.message.convert_emoji_reaction lazily, so this file evicts the mock
# and binds the real package. The eviction must fire ONLY when the registered
# module is the mock (MagicMock has no __file__, the same check
# conftest._ensure_discord_mock uses): in a shared pytest process a sibling
# file may already have performed the swap, and evicting the real package
# would import a SECOND copy whose Emoji/Reaction/PartialEmoji classes fail
# the first copy's isinstance checks in convert_emoji_reaction.
_cached_discord = sys.modules.get("discord")
if _cached_discord is not None and not hasattr(_cached_discord, "__file__"):
    for _cached_name in [name for name in sys.modules
                         if name == "discord" or name.startswith("discord.")]:
        sys.modules.pop(_cached_name)

from gateway.config import Platform, PlatformConfig
from plugins.platforms.discord.hub import (
    DiscordHubServer,
    _MAX_TRACKED_PROCESSING_REACTIONS,
    _PROCESSING_REACTION_EMOJI,
    _token_key,
)
from plugins.platforms.discord.hub_client import DiscordHubClientAdapter


def run(coro):
    return asyncio.run(coro)


# Bind paths come from the shared ``short_af_unix_path`` fixture: hub start()
# chmods the socket's parent directory 0o700, so the parent must be a directory
# the test owns (never the shared ``/tmp`` root — EPERM for non-root users) and
# short enough to bind under macOS's 104-byte sun_path limit.


class FakeRawMessage:
    def __init__(self):
        self.id = 1
        self.channel = SimpleNamespace(id=2)
        self.add_reaction = AsyncMock(return_value=None)
        self.remove_reaction = AsyncMock(return_value=None)


class FakeHubUser:
    id = 9001


@pytest.mark.platforms("posix")
def test_detach_reaps_processing_reaction_via_hub_rpc(tmp_path, short_af_unix_path):
    async def scenario():
        server = DiscordHubServer(short_af_unix_path)
        hub_user = FakeHubUser()

        class FakeDiscordConnection:
            def __init__(self):
                http = SimpleNamespace(
                    add_reaction=AsyncMock(return_value=None),
                    remove_own_reaction=AsyncMock(return_value=None),
                    remove_reaction=AsyncMock(return_value=None),
                )
                self._client = SimpleNamespace(
                    user=hub_user,
                    _connection=SimpleNamespace(http=http, self_id=hub_user.id),
                )

            async def disconnect(self):
                pass

        connection = FakeDiscordConnection()
        token_key = _token_key("fake-token")
        raw = FakeRawMessage()
        server._raw_messages[f"{token_key}:msg-1"] = raw

        async def fake_attach(generation_id, config_data, profile, profile_routes,
                              gate_credential=None, reaction_gate_reload=None, hermes_home=None,
                              gate_env=None):
            server._adapters[token_key] = connection

        server._attach_adapter = fake_attach
        await server.start()
        client = DiscordHubClientAdapter(PlatformConfig(token="fake-token"))
        client._socket_path = server.socket_path
        try:
            assert await client.connect()
            assert await client._call(
                "rpc",
                {
                    "token_key": client._token_key,
                    "method": "add_reaction",
                    "message_id": "msg-1",
                    "emoji": "👀",
                },
            )
            attached = server._clients[client._generation_id]
            assert f"{token_key}:msg-1" in attached.processing_reactions

            await client.disconnect()
            for _ in range(100):
                if client._generation_id not in server._clients:
                    break
                await asyncio.sleep(0.01)

            # Contract changed (live-session reap): the removal is issued on
            # the adapter's CURRENT session via the own-reaction route, never
            # on the cached message's (possibly closed) session.
            http = connection._client._connection.http
            http.remove_own_reaction.assert_awaited_once_with(raw.channel.id, raw.id, "👀")
            raw.remove_reaction.assert_not_awaited()
            assert client._generation_id not in server._clients
        finally:
            await server.stop()

    run(scenario())


@pytest.mark.platforms("posix")
def test_processing_reaction_tracking_is_bounded_and_dropped_on_detach(tmp_path, short_af_unix_path):
    async def scenario():
        server = DiscordHubServer(short_af_unix_path)

        class FakeDiscordConnection:
            def __init__(self):
                http = SimpleNamespace(
                    add_reaction=AsyncMock(return_value=None),
                    remove_own_reaction=AsyncMock(return_value=None),
                    remove_reaction=AsyncMock(return_value=None),
                )
                self._client = SimpleNamespace(
                    user=FakeHubUser(),
                    _connection=SimpleNamespace(http=http, self_id=FakeHubUser.id),
                )

            async def disconnect(self):
                pass

        connection = FakeDiscordConnection()
        token_key = _token_key("fake-token")

        async def fake_attach(generation_id, config_data, profile, profile_routes,
                              gate_credential=None, reaction_gate_reload=None, hermes_home=None,
                              gate_env=None):
            server._adapters[token_key] = connection

        server._attach_adapter = fake_attach
        await server.start()
        clients = []
        try:
            for index in range(3):
                client = DiscordHubClientAdapter(PlatformConfig(token="fake-token"))
                client._socket_path = server.socket_path
                assert await client.connect()
                clients.append(client)
                attached = server._clients[client._generation_id]
                for message_index in range(_MAX_TRACKED_PROCESSING_REACTIONS + 5):
                    message_id = f"g{index}-m{message_index}"
                    server._raw_messages[f"{token_key}:{message_id}"] = FakeRawMessage()
                    await client._call(
                        "rpc",
                        {
                            "token_key": client._token_key,
                            "method": "add_reaction",
                            "message_id": message_id,
                            "emoji": "👀",
                        },
                    )
                assert len(attached.processing_reactions) == _MAX_TRACKED_PROCESSING_REACTIONS
                await client.disconnect()
                for _ in range(100):
                    if client._generation_id not in server._clients:
                        break
                    await asyncio.sleep(0.01)
                assert client._generation_id not in server._clients

            assert not server._clients
            total_tracked = sum(len(c.processing_reactions) for c in server._clients.values())
            assert total_tracked == 0
        finally:
            await asyncio.gather(*(c.disconnect() for c in clients), return_exceptions=True)
            await server.stop()

    run(scenario())


@pytest.mark.platforms("posix")
def test_detach_reap_only_removes_processing_emoji_not_completion(tmp_path, short_af_unix_path):
    async def scenario():
        server = DiscordHubServer(short_af_unix_path)
        hub_user = FakeHubUser()

        class FakeDiscordConnection:
            def __init__(self):
                http = SimpleNamespace(
                    add_reaction=AsyncMock(return_value=None),
                    remove_own_reaction=AsyncMock(return_value=None),
                    remove_reaction=AsyncMock(return_value=None),
                )
                self._client = SimpleNamespace(
                    user=hub_user,
                    _connection=SimpleNamespace(http=http, self_id=hub_user.id),
                )

            async def disconnect(self):
                pass

        connection = FakeDiscordConnection()
        token_key = _token_key("fake-token")
        raw = FakeRawMessage()
        server._raw_messages[f"{token_key}:msg-1"] = raw

        async def fake_attach(generation_id, config_data, profile, profile_routes,
                              gate_credential=None, reaction_gate_reload=None, hermes_home=None,
                              gate_env=None):
            server._adapters[token_key] = connection

        server._attach_adapter = fake_attach
        await server.start()
        client = DiscordHubClientAdapter(PlatformConfig(token="fake-token"))
        client._socket_path = server.socket_path
        try:
            assert await client.connect()
            await client._call(
                "rpc",
                {
                    "token_key": client._token_key,
                    "method": "add_reaction",
                    "message_id": "msg-1",
                    "emoji": "👀",
                },
            )
            await client.disconnect()
            for _ in range(100):
                if client._generation_id not in server._clients:
                    break
                await asyncio.sleep(0.01)

            completion_calls = [
                call
                for call in raw.add_reaction.await_args_list
                if call.args and call.args[0] in {"✅", "❌"}
            ]
            assert not completion_calls
            http = connection._client._connection.http
            assert http.remove_own_reaction.await_count == 1
            assert http.remove_own_reaction.await_args.args[2] == "👀"
            raw.remove_reaction.assert_not_awaited()
        finally:
            await server.stop()

    run(scenario())


@pytest.mark.platforms("posix")
def test_successful_remove_reaction_clears_tracking_without_detach_reap(tmp_path, short_af_unix_path):
    async def scenario():
        server = DiscordHubServer(short_af_unix_path)
        hub_user = FakeHubUser()

        class FakeDiscordConnection:
            def __init__(self):
                http = SimpleNamespace(
                    add_reaction=AsyncMock(return_value=None),
                    remove_own_reaction=AsyncMock(return_value=None),
                    remove_reaction=AsyncMock(return_value=None),
                )
                self._client = SimpleNamespace(
                    user=hub_user,
                    _connection=SimpleNamespace(http=http, self_id=hub_user.id),
                )

            async def disconnect(self):
                pass

        connection = FakeDiscordConnection()
        token_key = _token_key("fake-token")
        raw = FakeRawMessage()
        server._raw_messages[f"{token_key}:msg-1"] = raw

        async def fake_attach(generation_id, config_data, profile, profile_routes,
                              gate_credential=None, reaction_gate_reload=None, hermes_home=None,
                              gate_env=None):
            server._adapters[token_key] = connection

        server._attach_adapter = fake_attach
        await server.start()
        client = DiscordHubClientAdapter(PlatformConfig(token="fake-token"))
        client._socket_path = server.socket_path
        try:
            assert await client.connect()
            attached = server._clients[client._generation_id]
            await client._call(
                "rpc",
                {
                    "token_key": client._token_key,
                    "method": "add_reaction",
                    "message_id": "msg-1",
                    "emoji": "👀",
                },
            )
            assert attached.processing_reactions
            await client._call(
                "rpc",
                {
                    "token_key": client._token_key,
                    "method": "remove_reaction",
                    "message_id": "msg-1",
                    "emoji": "👀",
                },
            )
            assert not attached.processing_reactions
            raw.remove_reaction.reset_mock()
            await client.disconnect()
            raw.remove_reaction.assert_not_awaited()
        finally:
            await client.disconnect()
            await server.stop()

    run(scenario())


def test_reap_removes_processing_reaction_on_live_session_not_cached_message(tmp_path):
    """Regression: the detach reap must issue the removal on the adapter's
    CURRENT client session, not the cached message's (closed) one.

    The cached ``discord.Message`` binds the session of the client that
    received it; after a hub reconnect that session is closed and
    ``message.remove_reaction`` dies with ``RuntimeError('Session is
    closed')`` inside the reap's ``contextlib.suppress`` — the 👀 stays.
    The reap must resolve the same live-session route as the reaction RPC
    branch (``_reaction_http_route``) instead. No socket is bound here, so
    this test is host-independent (no ``platforms`` marker)."""
    token = "tk-live"
    message_id = 8822
    raw_key = f"{token}:{message_id}"

    server = DiscordHubServer(tmp_path / "hub.sock")
    cached = FakeRawMessage()
    cached.id = message_id
    server._raw_messages[raw_key] = cached

    live_http = SimpleNamespace(
        remove_own_reaction=AsyncMock(return_value=None),
        remove_reaction=AsyncMock(return_value=None),
    )
    server._adapters[token] = SimpleNamespace(_client=SimpleNamespace(
        user=SimpleNamespace(id=FakeHubUser.id),
        _connection=SimpleNamespace(self_id=FakeHubUser.id, http=live_http),
    ))
    client = SimpleNamespace(
        token_key=token, processing_reactions=OrderedDict([(raw_key, None)]))

    run(server._reap_client_processing_reactions(client))

    # hub_user.id == self_id → the library's own-reaction route on the LIVE session.
    live_http.remove_own_reaction.assert_awaited_once_with(
        cached.channel.id, message_id, _PROCESSING_REACTION_EMOJI)
    live_http.remove_reaction.assert_not_awaited()
    # The cached message's dead-session path must not be touched.
    cached.remove_reaction.assert_not_awaited()
    # Tracking still clears even though the removal went through the live session.
    assert client.processing_reactions == OrderedDict()
