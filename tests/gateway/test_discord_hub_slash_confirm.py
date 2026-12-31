"""A confirm button drawn by the hub must run the handler held by the gateway that asked."""

from collections import UserDict
from contextvars import ContextVar
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway.config import PlatformConfig
from plugins.platforms.discord.adapter import DiscordAdapter
from plugins.platforms.discord.hub import DiscordHubServer, _token_key
from plugins.platforms.discord.hub_client import DiscordHubClientAdapter
from tools import slash_confirm

_PROCESS = ContextVar("process", default="hub")


class _PerProcess(UserDict):
    """The hub and the gateway are separate processes, so neither sees the other's prompts."""

    stores = {"hub": {}, "gateway": {}}
    data = property(lambda self: self.stores[_PROCESS.get()], lambda self, _value: None)


@pytest.mark.asyncio
async def test_a_click_in_the_hub_answers_the_gateway_prompt_once(short_af_unix_path, monkeypatch):
    monkeypatch.setenv("DISCORD_ALLOW_ALL_USERS", "true")
    monkeypatch.setattr(slash_confirm, "_pending", _PerProcess())
    views, server = [], DiscordHubServer(short_af_unix_path)
    transport = DiscordAdapter(PlatformConfig(token="fake-token"))
    transport._client = SimpleNamespace(close=AsyncMock())

    async def send(**kwargs):
        views.append(kwargs["view"])
        return SimpleNamespace(id=1)

    transport._resolve_channel = AsyncMock(return_value=SimpleNamespace(send=send))
    transport.disconnect = AsyncMock()

    async def attach(_generation, config, *_args, **_kwargs):
        server._adapters[_token_key(config["token"])] = transport

    server._attach_adapter = attach
    await server.start()
    _PROCESS.set("gateway")
    client = DiscordHubClientAdapter(PlatformConfig(token="fake-token"))
    client._socket_path = server.socket_path
    choices, replies = [], []

    async def answered(choice):
        choices.append(choice)
        return "reloaded"

    def click():
        return SimpleNamespace(
            user=SimpleNamespace(id=7, display_name="alice", roles=[]), message=SimpleNamespace(embeds=[]),
            response=SimpleNamespace(send_message=AsyncMock(), edit_message=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock(side_effect=lambda text, **_: replies.append(text))))

    try:
        assert await client.connect()
        for confirm_id in ("old", "new"):
            slash_confirm.register("session", confirm_id, "reload-mcp", answered)
            assert (await client.send_slash_confirm("42", "Reload", "Sure?", "session", confirm_id)).success
        _PROCESS.set("hub")
        superseded, current = views
        await current._resolve(click(), "once", None, "Approved once")
        assert choices == ["once"] and replies == ["reloaded"]
        await superseded._resolve(click(), "once", None, "Approved once")
        assert choices == ["once"] and "no longer active" in replies[-1]
    finally:
        await client.disconnect()
        await server.stop()
