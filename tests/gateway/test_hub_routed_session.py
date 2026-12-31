"""During a restart two gateways share a hub: a routed message runs where its session does, once.

The hub delivers by the key of the chat a message arrived in and cannot know the session it is routed to.
"""

import asyncio
from unittest.mock import AsyncMock

import pytest

from gateway.config import Platform, PlatformConfig
from gateway.platforms.event import MessageEvent
from gateway.run_drain_queue import serialize_drain_event
from gateway.session import SessionSource
from gateway.session_identity import replace_source
from gateway.session_route import SessionRoute
from plugins.platforms.discord.hub import DiscordSessionRouter
from plugins.platforms.discord.hub_client import DiscordHubClientAdapter
from plugins.platforms.matrix.hub_client import MatrixHubClientAdapter
from tests.gateway.test_discord_hub_handoff import _router_rpc


class _Hub:
    def __init__(self, platform):
        self.platform = platform
        self.router = DiscordSessionRouter(version_field=f"_{platform.value}_hub_version")
        self.dm = SessionSource(platform=platform, chat_id="8000", chat_type="dm", user_id="1")
        self.thread = SessionSource(platform=platform, chat_id="77", chat_type="thread", thread_id="77", user_id="1")
        self.ran, self.started, self.finish = [], asyncio.Event(), asyncio.Event()

    def gateway(self, name):
        client = {Platform.DISCORD: DiscordHubClientAdapter, Platform.MATRIX: MatrixHubClientAdapter}[self.platform]
        adapter = client(PlatformConfig(token="fake", typing_indicator=False))
        adapter._generation_id = name
        adapter._send_with_retry = AsyncMock()
        rpc = _router_rpc(self.router, adapter)

        async def call(method, params=None):
            return await rpc(method, params) if method != "delivery_receipt" else True

        async def route(event):
            if event.source.thread_id:
                event.source = replace_source(event.source, route=SessionRoute(session_key=self.key(self.dm)))

        async def run(event):
            self.ran.append((name, event.text))
            self.started.set()
            await self.finish.wait()

        async def deliver(key, record):
            asyncio.get_running_loop().create_task(adapter._receive_event({"session_key": key, "record": record}))

        adapter._call = call
        adapter.set_session_router(route)
        adapter.set_message_handler(run)
        adapter.set_busy_session_handler(None)
        self.router.attach(name, deliver)
        self.key = adapter._source_session_key
        return adapter

    async def say(self, text, source, **fields):
        event = MessageEvent(text=text, source=replace_source(source), message_id=text, **fields)
        await self.router.route(self.key(source), serialize_drain_event(self.key(source), event))
        await asyncio.sleep(0.05)

    async def idle(self):
        self.finish.set()
        for _ in range(200):
            if not self.router.owners_snapshot():
                return
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", [Platform.DISCORD, Platform.MATRIX])
@pytest.mark.parametrize("first, second", [("dm", "thread"), ("thread", "dm")])
async def test_both_chats_meet_in_the_gateway_that_runs_the_session(platform, first, second):
    hub = _Hub(platform)
    hub.gateway("old")
    await hub.say("first", getattr(hub, first))
    await asyncio.wait_for(hub.started.wait(), 5)
    hub.gateway("new")
    await hub.say("second", getattr(hub, second))
    assert hub.ran == [("old", "first")]
    await hub.idle()
    assert hub.ran == [("old", "first"), ("old", "second")]

    # Nothing keeps either chat with the old gateway once the session is idle.
    assert hub.router.owners_snapshot() == {} and hub.router.undelivered == []
    await hub.say("third", hub.thread)
    assert hub.ran[2:] == [("new", "third")]


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", [Platform.DISCORD, Platform.MATRIX])
async def test_a_closing_gateway_hands_a_routed_message_on(platform):
    hub = _Hub(platform)
    hub.finish.set()
    old = hub.gateway("old")

    async def refuse(event):
        assert await old.handoff_event(event, old._event_session_key(event))

    old.set_message_handler(refuse)
    await hub.say("first", hub.dm)  # the hub has seen the session's own key before
    hub.gateway("new")
    hub.router.attach("old", hub.router._clients["old"])
    await hub.say("second", hub.thread)
    assert hub.ran == [("new", "second")]


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", [Platform.DISCORD, Platform.MATRIX])
async def test_a_routed_edit_that_starts_no_turn_keeps_no_session(platform):
    hub = _Hub(platform)
    hub.finish.set()
    hub.gateway("old")
    await hub.say("edited", hub.thread, edit_id="edited:1")
    assert hub.ran == [("old", "edited")]
    assert hub.router.owners_snapshot() == {}

    hub.gateway("new")
    await hub.say("next", hub.dm)
    assert hub.ran[1:] == [("new", "next")]
