"""Editing a Discord message rolls the conversation back to it and runs the new text.

Everything between Discord's servers and the model is real: discord.py, the hub process's adapter,
the hub socket, the gateway's adapter and runner, the agent and its SessionDB. In the "direct" world
there is no hub and the gateway connects to Discord itself.
"""

import asyncio
import contextlib
import json
import re
import sys
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio

# tests/gateway/conftest.py installs a discord mock; these tests need the real library.
if not hasattr(sys.modules.get("discord"), "__file__"):
    for _name in [name for name in sys.modules if name.partition(".")[0] == "discord"]:
        del sys.modules[_name]

import discord

from agent.context_compressor import _SUMMARY_END_MARKER, HISTORICAL_TASK_HEADING, SUMMARY_PREFIX
from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.run import GatewayRunner
from gateway.stream_consumer import GatewayStreamConsumer
from hermes_state import SessionDB
from openai.types.chat import ChatCompletion
from plugins.platforms.discord.adapter import DiscordAdapter
from plugins.platforms.discord.hub import DiscordHubServer
from plugins.platforms.discord.hub_client import DiscordHubClientAdapter
from run_agent import AIAgent
from tools import slash_confirm

ALICE, BOB, BOT = "7", "8", "999"
KEY = "agent:main:discord:dm:42"
CHANNEL = {"id": "42", "type": 1, "recipients": [{"id": ALICE, "username": "alice", "discriminator": "0", "avatar": None}]}
DONE = "Rolled back to your edited message."
NOT_UNDONE = f"{DONE} Actions taken by the removed replies were not undone."
NOT_RUN = "The conversation could not be rolled back, so your edited message was not run."
STOPPED_NOT_RUN = f"{NOT_RUN} The reply in progress was stopped."
TAKEN = "A newer command took over, so your edited message was not run."
TAKEN_CUT = f"{TAKEN} The conversation was already rolled back, so send the message again if you still want it."
TOOL_CALL = {"tool_calls": [{"id": "t", "type": "function", "function": {"name": "todo", "arguments": "{}"}}]}


class Discord:
    """Discord's servers: the events they push to the bot and the messages the bot posts."""

    def __init__(self, monkeypatch):
        self.client, self.posts, self.prompts, self.messages, self.edits = None, [], [], {}, 0
        monkeypatch.setattr(discord.Client, "start", lambda client, _token: self._run(client))
        monkeypatch.setattr(discord.http.HTTPClient, "request", lambda _, route, **kw: self._request(route, **kw))
        monkeypatch.setattr(discord.webhook.async_.AsyncWebhookAdapter, "request",
                            lambda _, route, **kw: self._answer_click(**kw))
        monkeypatch.setattr(DiscordAdapter, "_start_liveness_probe", lambda _self: None)

    async def _run(self, client):
        await client._async_setup_hook()
        client._ready.set()
        client._connection.user = discord.ClientUser(state=client._connection, data=self._user(BOT))
        self.client = client
        client.dispatch("ready")
        await asyncio.Event().wait()

    async def _request(self, route, *, form=None, **kwargs):
        if route.method == "POST" and route.path.endswith("/messages"):
            body = kwargs.get("json") or json.loads(form[0]["value"])
            sent = self._post(body)
            if body.get("components"):
                self.prompts.append((sent["id"], body))
            return sent
        if route.method == "PATCH":
            return self._message(route.url.rpartition("/")[2], "", BOT)
        if route.path == "/channels/{channel_id}/messages":
            return [self.messages[message_id] for message_id in sorted(self.messages, reverse=True)]
        if route.path == "/channels/{channel_id}/messages/{message_id}":
            return self.messages[route.url.rpartition("/")[2]]
        return CHANNEL if route.path == "/channels/{channel_id}" else []

    async def _answer_click(self, *, payload=None, multipart=None, **_):
        body = payload or json.loads(multipart[0]["value"])
        return {**self._post(body.get("data") or body), "interaction": {"id": "1", "type": 3}}

    def _post(self, body):
        self.posts.append(body)
        return self._message(str(5000 + len(self.posts)), body.get("content") or "", BOT)

    @staticmethod
    def _user(user_id):
        return {"id": user_id, "username": f"user{user_id}", "discriminator": "0", "avatar": None, "bot": user_id == BOT}

    def _message(self, message_id, text, author, edited=None, **extra):
        return {"id": message_id, "channel_id": "42", "author": self._user(author), "content": text, "type": 0,
                "timestamp": "2026-01-01T00:00:00+00:00", "edited_timestamp": edited, "tts": False, "pinned": False,
                "mention_everyone": False, "mentions": [], "mention_roles": [], "attachments": [], "embeds": [], **extra}

    def _push(self, event, data):
        self.client.loop.call_soon_threadsafe(getattr(self.client._connection, f"parse_{event}"), data)

    def post(self, message_id, text, author=ALICE, edited=None, **extra):
        self.messages[message_id] = self._message(message_id, text, author, edited, **extra)
        return self.messages[message_id]

    def send(self, message_id, text, author=ALICE, **extra):
        self._push("message_create", self.post(message_id, text, author, **extra))

    def edit(self, message_id, text, author=ALICE, *, forget=False, **extra):
        if forget:
            self.client.loop.call_soon_threadsafe(self.client._connection._messages.clear)
        self.edits += 1
        edited = f"2026-01-01T00:00:{self.edits:02d}+00:00"
        self._push("message_update", self.post(message_id, text, author, edited, **extra))

    def click(self, label, prompt=-1, user=ALICE):
        message_id, post = self.prompts[prompt]
        button = next(b for row in post["components"] for b in row["components"] if b["label"] == label)
        self._push("interaction_create", {
            "id": "1", "application_id": BOT, "type": 3, "token": "t", "version": 1, "channel": CHANNEL,
            "attachment_size_limit": 0, "user": self._user(user), "message": self._message(message_id, "", BOT),
            "data": {"custom_id": button["custom_id"], "component_type": 2}})

    @property
    def texts(self):
        return [(post.get("content") or "").partition("\n\n")[0] for post in self.posts]


class Held:
    """A model call that ignores the interrupt and answers only when told to."""

    def __init__(self, reply):
        self.reply, self.started, self.finish = reply, threading.Event(), threading.Event()

    def __call__(self):
        self.started.set()
        assert self.finish.wait(60)
        return self.reply


class Model:
    """The model's side of the API: what it was sent and the replies it gives."""

    def __init__(self, monkeypatch):
        self.asked, self.script = [], []
        for name in ("_interruptible_api_call", "_interruptible_streaming_api_call"):
            monkeypatch.setattr(AIAgent, name, lambda _agent, kwargs, **_: self._reply(kwargs))

    def _reply(self, kwargs):
        turns = [m["content"].partition("\n\n[System note")[0] for m in kwargs["messages"] if m["role"] == "user"]
        self.asked.append(turns)
        step = self.script.pop(0) if self.script else {"content": f"answer to {turns[-1]}"}
        message = step() if callable(step) else step
        return ChatCompletion.model_validate({
            "id": "c", "object": "chat.completion", "created": 0, "model": "test-model",
            "choices": [{"index": 0, "finish_reason": "tool_calls" if "tool_calls" in message else "stop",
                         "message": {"role": "assistant", "content": None, **message}}]})


async def until(condition, seconds=60):
    async with asyncio.timeout(seconds):
        while not condition():
            await asyncio.sleep(0.02)


class World:
    def __init__(self, home, socket_path, monkeypatch, direct=False):
        self.home, self.monkeypatch, self.gateways, self.held = home, monkeypatch, [], []
        self.discord, self.model = Discord(monkeypatch), Model(monkeypatch)
        self.hub = None if direct else DiscordHubServer(socket_path)
        # The hub is another process in production, and gateways block while they ask it things.
        self.hub_loop = asyncio.new_event_loop()
        threading.Thread(target=self.hub_loop.run_forever, daemon=True).start()

    async def in_hub(self, call):
        if self.hub:
            await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(call(self.hub), self.hub_loop))

    async def add_gateway(self, starting=False):
        runner = GatewayRunner(GatewayConfig(sessions_dir=self.home / "sessions"))
        runner._startup_restore_in_progress = starting
        self.monkeypatch.setattr(runner, "_run_post_turn_hooks", AsyncMock())
        runner._running = True
        config = PlatformConfig(enabled=True, token="fake-token", typing_indicator=False)
        adapter = DiscordHubClientAdapter(config) if self.hub else DiscordAdapter(config)
        if self.hub:
            adapter._socket_path = self.hub.socket_path
        adapter.gateway_runner = runner
        runner.adapters = {Platform.DISCORD: adapter}
        runner._wire_adapter_handlers(adapter)
        self.gateways.append(SimpleNamespace(runner=runner, adapter=adapter))
        assert await adapter.connect()
        return self.gateways[-1]

    async def start(self):
        await self.in_hub(DiscordHubServer.start)
        self.runner = (await self.add_gateway()).runner
        self.db = self.runner.session_store._db
        for name in ("earlier", "another"):  # not the user's first contact, which adds an introduction
            self.db.create_session(name, "discord")

    async def stop(self):
        for held in self.held:
            held.finish.set()
        try:
            for gateway in self.gateways:  # a turn left running would retry the real API and keep pytest alive
                gateway.runner._interrupt_running_turn(
                    KEY, interrupt_reason="Stop requested", invalidation_reason="test over")
                await gateway.adapter.disconnect()
                await until(lambda: not gateway.runner._is_session_running(KEY))
        finally:
            await self.in_hub(DiscordHubServer.stop)
            self.hub_loop.call_soon_threadsafe(self.hub_loop.stop)

    async def says(self, text):
        await until(lambda: text in self.discord.texts)

    async def say(self, *messages):
        for message_id, text in messages:
            self.discord.send(message_id, text)
            await self.says(f"answer to {text}")
        await self.idle()

    async def idle(self):
        adapter = self.runner.adapters[Platform.DISCORD]
        await until(lambda: not self.runner._is_session_running(KEY) and KEY not in adapter._active_sessions)

    async def restart(self, starting=False):
        await self.gateways[-1].adapter.disconnect()
        await self.in_hub(DiscordHubServer.stop)
        self.hub = self.hub and DiscordHubServer(self.hub.socket_path)
        await self.in_hub(DiscordHubServer.start)
        self.runner = (await self.add_gateway(starting)).runner

    async def hold(self, reply, message_id="11"):
        """Send a second message and keep its reply from finishing."""
        self.held.append(Held(reply))
        self.model.script.append(self.held[-1])
        self.discord.send(message_id, "second")
        await until(self.held[-1].started.is_set)
        return self.held[-1].finish

    @property
    def session_id(self):
        return self.runner.session_store.peek_session_id(KEY)

    @property
    def history(self):
        """What people said, as the next turn will see it."""
        rows = self.db.get_messages_as_conversation(self.session_id)
        return [row["content"].partition("\n\n[System note")[0] for row in rows if row["role"] == "user"]


@pytest_asyncio.fixture
async def world(request, tmp_path, short_af_unix_path, monkeypatch):
    monkeypatch.setenv("GOFLAGS", "-buildvcs=false")  # building the Go helpers must not lock the checkout's index
    monkeypatch.setenv("HERMES_GATEWAY_LOCK_DIR", str(tmp_path / "locks"))  # shared by the whole machine otherwise
    home = tmp_path / ".hermes"
    home.mkdir()
    (home / "config.yaml").write_text(
        "model: {provider: custom, default: test-model, base_url: 'http://127.0.0.1:1/v1', api_key: k,"
        " context_length: 200000}\n"
        "auxiliary: {title_generation: {enabled: false}}\ndisplay: {tool_progress: 'off'}\n")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("DISCORD_ALLOWED_USERS", f"{ALICE},{BOB}")
    monkeypatch.setattr("gateway.run._hermes_home", home)
    world = World(home, short_af_unix_path, monkeypatch, direct=getattr(request, "param", "") == "direct")
    await world.start()
    yield world
    await world.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("forgotten", [False, True], ids=["cached", "not-cached"])
async def test_editing_the_latest_message_runs_it_again_each_time(world, monkeypatch, forgotten):
    plugin_events = []
    monkeypatch.setattr(DiscordAdapter, "_platform_events_subscribed", staticmethod(lambda: True))
    monkeypatch.setattr(DiscordAdapter, "_fire_platform_event", AsyncMock(
        side_effect=lambda event, _source: plugin_events.append(event["event_type"])))
    await world.say(("10", "first"), ("11", "second"))
    for text in ("changed", "changed again"):
        world.discord.edit("11", text, forget=forgotten)
        await world.says(f"answer to {text}")
        assert world.model.asked[-1] == world.history == ["first", text]
    assert world.discord.texts.count(DONE) == 2
    assert plugin_events == ([] if forgotten else ["message_edited"] * 2)
    # The rerun kept its message id, so a repeated delivery of the message is still recognised.
    assert world.db.has_platform_message_id(world.session_id, "11")
    world.discord.send("11", "changed again")
    await world.say(("12", "third"))
    assert world.model.asked[-1] == ["first", "changed again", "third"] and len(world.model.asked) == 5


@pytest.mark.asyncio
@pytest.mark.parametrize("world", ["direct"], indirect=True)
@pytest.mark.parametrize("forgotten", [False, True], ids=["cached", "not-cached"])
async def test_a_gateway_without_the_hub_applies_an_edit(world, forgotten):
    assert type(world.runner.adapters[Platform.DISCORD]) is DiscordAdapter
    await world.say(("10", "first"), ("11", "second"))
    world.discord.edit("11", "changed", forget=forgotten)
    await world.says("answer to changed")
    assert world.model.asked == [["first"], ["first", "second"], ["first", "changed"]]
    assert world.history == ["first", "changed"] and world.discord.texts.count(DONE) == 1
    await world.say(("12", "third"))
    assert world.model.asked[-1] == world.history == ["first", "changed", "third"]


@pytest.mark.asyncio
async def test_the_rerun_keeps_the_replied_to_message_and_the_attachment(world, monkeypatch):
    monkeypatch.setattr(discord.http.HTTPClient, "get_from_cdn", AsyncMock(return_value=b"what the file says"))
    url = "https://cdn.invalid/notes.txt"
    extra = {"type": 19, "message_reference": {"message_id": "9", "channel_id": "42"},
             "referenced_message": world.discord._message("9", "an earlier answer", BOT),
             "attachments": [{"id": "1", "filename": "notes.txt", "size": 18, "url": url, "proxy_url": url,
                              "content_type": "text/plain"}]}
    await world.say(("10", "first"))
    world.model.script += [{"content": "second reply"}, {"content": "changed reply"}]
    world.discord.send("11", "second", **extra)
    await world.says("second reply")
    await world.idle()
    world.discord.edit("11", "changed", **extra)
    await world.says("changed reply")
    # Each download is saved under a name of its own.
    sent, rerun = ([re.sub(r"doc_\w+_notes", "notes", turn) for turn in turns] for turns in world.model.asked[1:])
    assert "an earlier answer" in sent[-1] and "what the file says" in sent[-1] and sent[-1].endswith("second")
    assert rerun == ["first", sent[-1].removesuffix("second") + "changed"]


@pytest.mark.asyncio
async def test_updates_that_are_not_the_authors_edit_change_nothing(world, monkeypatch):
    await world.say(("10", "first"), ("11", "second"))
    before = len(world.discord.posts)
    world.discord.edit("11", "second", forget=True)  # a link preview loaded
    world.discord.edit("11", "not mine", BOB)
    world.discord.edit("11", "a bot", BOT)
    world.discord.edit("9", "never taken")
    await asyncio.sleep(0.5)
    with monkeypatch.context() as revoked:
        revoked.setenv("DISCORD_ALLOWED_USERS", BOB)
        revoked.setattr(next(iter(world.hub._adapters.values())), "_allowed_user_ids", {BOB})
        world.discord.send("12", "a new message is refused too")
        world.discord.edit("11", "no longer allowed")
        await asyncio.sleep(0.5)
    assert len(world.discord.posts) == before
    await world.say(("13", "third"))
    assert world.model.asked[2:] == [["first", "second", "third"]]


@pytest.mark.asyncio
async def test_a_running_reply_is_stopped_before_the_history_changes(world):
    await world.say(("10", "first"))
    world.model.script.append(TOOL_CALL)
    finish = await world.hold({"content": "too late"})
    world.discord.edit("11", "changed")
    await asyncio.sleep(1)
    assert len(world.model.asked) == 3 and world.history == ["first", "second"]  # it can still write
    finish.set()
    await world.says("answer to changed")
    assert world.model.asked[-1] == world.history == ["first", "changed"]
    assert NOT_UNDONE in world.discord.texts and "too late" not in world.discord.texts


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["approved", "not-cached", "cancelled", "expired", "stale", "superseded"])
async def test_an_older_message_waits_for_its_author(world, ending):
    await world.say(("10", "first"), ("11", "second"), ("12", "third"))
    world.discord.edit("10", "changed", forget=ending == "not-cached")
    await until(lambda: world.discord.prompts)
    assert "removes 2 later messages" in json.dumps(world.discord.prompts[0][1])
    world.discord.click("Approve Once", user=BOB)
    if ending == "cancelled":
        world.discord.click("Cancel")
    if ending == "expired":
        slash_confirm._pending[KEY]["created_at"] = 0
        world.discord.click("Approve Once")
        await world.says("This prompt is no longer active. Nothing was changed.")
    if ending == "stale":
        await world.say(("13", "fourth"))
        world.discord.click("Approve Once")
        await until(lambda: any(t.startswith("The conversation changed after your edit") for t in world.discord.texts))
    if ending == "superseded":
        world.discord.edit("10", "changed again")
        await until(lambda: len(world.discord.prompts) == 2)
        world.discord.click("Approve Once", prompt=0)
        await world.says("This prompt is no longer active. Nothing was changed.")
    unchanged = ["first", "second", "third", *(["fourth"] if ending == "stale" else [])]
    assert world.history == unchanged and DONE not in world.discord.texts
    if ending in ("cancelled", "expired", "stale"):
        await world.say(("14", "fifth"))
        assert world.model.asked[-1] == [*unchanged, "fifth"]
        return
    world.discord.click("Approve Once")
    text = "changed again" if ending == "superseded" else "changed"
    await world.says(f"answer to {text}")
    assert world.model.asked[-1] == world.history == [text]


async def compacted(world):
    await world.say(("10", "first"), ("11", "second"))
    world.db.archive_and_compact(world.session_id, [{"role": "user", "content": "summary"}])


async def merged(world):
    world.discord.send("11", "second")
    world.discord.send("12", "third")
    await world.says("answer to second\nthird")


async def steered(world):
    world.model.script.append(TOOL_CALL)
    finish = await world.hold({"content": "steered reply"})
    world.discord.send("12", "also this")
    await until(lambda: any("Steered" in text or "Redirected" in text for text in world.discord.texts))
    finish.set()
    await until(lambda: not world.runner._is_session_running(KEY))


async def retried_together(world):
    await world.say(("10", "first"))
    for message_id, text in (("11", "second"), ("12", "third")):  # two turns that ended without an answer
        world.db.append_message(world.session_id, "user", text, platform_message_id=message_id, display_metadata={
            "message_parts": {message_id: ""}, "message_author": ALICE})
    world.discord.send("13", "/retry")
    await until(lambda: len(world.model.asked) == 2)
    await world.idle()


@pytest.mark.asyncio
@pytest.mark.parametrize("arrange, message_id, reason", [
    (compacted, "11", "is now part of a summary"),
    (merged, "12", "was handled together with others"),
    (steered, "12", "was added to a reply already in progress"),
    (retried_together, "12", "was handled together with others"),
], ids=["compacted", "merged", "steered", "retried-together"])
async def test_a_message_that_cannot_be_cut_out_is_left_alone(world, arrange, message_id, reason):
    await arrange(world)
    before, asked = world.history, len(world.model.asked)
    world.discord.edit(message_id, "changed")
    await world.says(f"Your edit was not applied: that message {reason}, so the conversation cannot be rolled "
                     "back to it. Nothing was changed.")
    assert world.history == before and len(world.model.asked) == asked


async def behind_summary(world):
    """Both turns were folded into a summary that the last message now follows in one row."""
    await world.say(("10", "first"), ("11", "second"))
    turn = [row for row in world.db.get_messages(world.session_id) if row["role"] == "user"][-1]
    summary = f"{SUMMARY_PREFIX}\n{HISTORICAL_TASK_HEADING}\nfirst\n\n{_SUMMARY_END_MARKER}"
    world.db.archive_and_compact(world.session_id, [
        {**turn, "content": f"{summary}\n\nsecond"}, {"role": "assistant", "content": "answer to second"}])


@pytest.mark.asyncio
@pytest.mark.parametrize("arrange", ["plain", "behind-summary", "failed"])
async def test_a_retried_message_can_still_be_edited(world, monkeypatch, arrange):
    await (world.say(("10", "first"), ("11", "second")) if arrange == "plain" else behind_summary(world))
    posted = len(world.discord.posts)
    with monkeypatch.context() as patched:
        if arrange == "failed":
            patched.setattr(world.runner, "_run_agent", AsyncMock(side_effect=RuntimeError("broken")))
        world.discord.send("12", "/retry", author=BOB)
        await until(lambda: len(world.discord.posts) > posted)
        await world.idle()
    assert world.history[-1] == "second" and len(world.history) == 2
    world.discord.edit("11", "changed")
    await until(lambda: len(world.model.asked) == (3 if arrange == "failed" else 4))
    await world.idle()
    assert world.discord.texts.count(DONE) == 1 and world.history[-1] == "changed" and len(world.history) == 2
    assert world.model.asked[-1][-1].endswith("changed") and "second" not in " ".join(world.model.asked[-1])


@pytest.mark.asyncio
async def test_an_edited_message_is_kept_when_its_rerun_fails(world, monkeypatch):
    await behind_summary(world)
    monkeypatch.setattr(world.runner, "_run_agent", AsyncMock(side_effect=RuntimeError("broken")))
    world.discord.edit("11", "changed")
    await world.says(DONE)
    await world.idle()
    assert world.history[-1] == "changed" and len(world.history) == 2


@pytest.mark.asyncio
async def test_a_queued_message_is_replaced_where_it_waits(world):
    await world.say(("10", "first"))
    world.runner._agent_has_active_subagents = lambda _agent: True  # follow-ups wait instead of steering
    finish = await world.hold({"content": "second reply"})
    for message_id, text in (("12", "third"), ("13", "fourth")):
        world.discord.send(message_id, text)
        await until(lambda: world.runner._find_queued_copy_by_message_id(
            KEY, message_id, world.gateways[0].adapter) is not None)
        world.discord.edit(message_id, f"{text} changed")
    await asyncio.sleep(0.5)
    finish.set()
    await world.says("answer to fourth changed")
    assert world.model.asked[-1] == ["first", "second", "third changed", "fourth changed"]
    assert DONE not in world.discord.texts


@pytest.mark.asyncio
async def test_waiting_messages_keep_their_order_when_a_reply_fails(world, monkeypatch):
    await world.say(("10", "first"))
    queued = asyncio.Event()

    async def fail(*_args, **_kwargs):
        await queued.wait()
        raise RuntimeError("broken")

    with monkeypatch.context() as patched:
        patched.setattr(world.runner, "_run_agent", fail)
        for message_id, text in (("11", "second"), ("12", "third"), ("13", "fourth")):
            world.discord.send(message_id, text)
            await until(lambda: world.runner._is_session_running(KEY) if text == "second" else (
                world.runner._find_queued_copy_by_message_id(KEY, message_id, world.gateways[0].adapter)))
    queued.set()
    await until(lambda: len(world.model.asked) == 3)
    await world.idle()
    assert re.findall("first|second|third|fourth", " ".join(world.history)) == ["first", "second", "third", "fourth"]


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["interrupting", "cancelling", "waiting"])
async def test_a_reply_that_fails_to_stop_does_not_block_the_conversation(world, monkeypatch, fault):
    await world.say(("10", "first"))
    world.runner._agent_has_active_subagents = lambda _agent: True  # follow-ups wait instead of steering
    finish = await world.hold({"content": "too late"})
    adapter = world.gateways[0].adapter
    world.discord.send("12", "third")
    await until(lambda: adapter._pending_messages.get(KEY))
    with monkeypatch.context() as patched:
        broken = Mock(side_effect=RuntimeError("broken"))
        if fault == "interrupting":
            patched.setattr(world.runner, "_interrupt_running_turn", broken)
        if fault == "cancelling":
            patched.setattr(adapter, "cancel_session_processing", broken)
        if fault == "waiting":
            patched.setattr("gateway.run_message_edit._STOP_SECONDS", 0.5)
        world.discord.edit("11", "changed")
        await until(lambda: any(text.startswith(NOT_RUN) for text in world.discord.texts))
    world.discord.send("13", "fourth")
    await asyncio.sleep(1)
    assert world.model.asked == [["first"], ["first", "second"]]  # the stopped reply can still write
    finish.set()
    await world.says("answer to fourth")
    await world.idle()
    assert world.history == ["first", "second", "third", "fourth"] and "too late" not in world.discord.texts
    assert [text for text in world.discord.texts if "rolled back" in text] == [STOPPED_NOT_RUN]


@pytest.mark.asyncio
async def test_a_waiting_message_runs_after_the_edited_one(world):
    await world.say(("10", "first"))
    world.runner._agent_has_active_subagents = lambda _agent: True
    finish = await world.hold({"content": "too late"})
    world.discord.send("12", "third")
    await until(lambda: world.gateways[0].adapter._pending_messages.get(KEY))
    world.discord.edit("11", "changed")
    await asyncio.sleep(1)
    assert len(world.model.asked) == 2
    finish.set()
    await world.says("answer to third")
    assert world.model.asked[2:] == [["first", "changed"], ["first", "changed", "third"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("moment", ["flushing", "sending"])
async def test_a_message_next_in_line_runs_after_the_edited_one(world, monkeypatch, moment):
    """The finished reply has taken the next message off the queue, but not started on it."""
    await world.say(("10", "first"))
    world.runner._agent_has_active_subagents = lambda _agent: True  # follow-ups wait instead of steering
    adapter, reached = world.gateways[0].adapter, asyncio.Event()
    run, send = GatewayStreamConsumer.run, adapter.send

    async def slow_run(consumer):
        await run(consumer)
        if not reached.is_set():
            reached.set()
            while world.runner._is_session_running(KEY):  # like a last flush, it outlives being cancelled
                with contextlib.suppress(asyncio.CancelledError):
                    await asyncio.sleep(0.02)

    async def slow_send(chat_id, content, *args, **kwargs):
        if content == "answer to second":
            reached.set()
            await asyncio.Event().wait()
        return await send(chat_id, content, *args, **kwargs)

    if moment == "flushing":
        monkeypatch.setattr(GatewayStreamConsumer, "run", slow_run)
    else:
        monkeypatch.setattr(adapter, "send", slow_send)
    finish = await world.hold({"content": "answer to second"})
    for message_id, text in (("12", "third"), ("13", "fourth")):
        world.discord.send(message_id, text)
        await until(lambda: world.runner._find_queued_copy_by_message_id(KEY, message_id, adapter))
    finish.set()
    await reached.wait()
    world.discord.edit("11", "changed")
    await world.says("answer to fourth")
    await world.idle()
    assert world.model.asked[2:] == [
        ["first", "changed"], ["first", "changed", "third"], ["first", "changed", "third", "fourth"]]
    assert "answer to second" not in world.discord.texts and world.discord.texts.count("answer to third") == 1


@pytest.mark.asyncio
async def test_a_failed_rewind_never_runs_the_edited_text(world, monkeypatch):
    await world.say(("10", "first"), ("11", "second"))

    def fail(*_args, **_kwargs):
        raise OSError("disk full")

    with monkeypatch.context() as patched:
        patched.setattr(SessionDB, "rewind_to_message", fail)
        world.discord.edit("11", "changed")
        await world.says("The conversation could not be rolled back, so your edited message was not run.")
    await world.say(("12", "third"))
    assert world.model.asked[2:] == [["first", "second", "third"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("command, moment", [
    ("/stop", "ending"), ("/stop", "settling"), ("/stop", "rewinding"), ("/stop", "telling"), ("/new", "ending"),
    ("/new", "telling"), ("/new", "failing")])
async def test_a_command_during_a_rollback_ends_the_edit(world, monkeypatch, ids, command, moment):
    first, second, third, fourth, stop, fifth = ids
    await world.say((first, "first"))
    world.runner._agent_has_active_subagents = lambda _agent: True  # follow-ups wait instead of steering
    finish = await world.hold({"content": "too late"}, second)
    adapter = world.gateways[0].adapter
    settle, send, rewind = adapter.settle_messages, adapter.send, SessionDB.rewind_to_message
    reached, go = threading.Event(), threading.Event()

    async def slow_settle(message_ids, reopened=""):
        if reopened:
            reached.set()
            await until(go.is_set)
        return await settle(message_ids, reopened)

    def slow_rewind(*args, **kwargs):
        result = rewind(*args, **kwargs)
        reached.set()
        assert go.wait(60)
        return result

    async def slow_send(chat_id, content, *args, **kwargs):
        if moment in ("telling", "failing") and content == DONE:
            reached.set()
            await until(go.is_set)
        elif moment == "ending" and not world.runner._is_session_running(KEY):
            # The command has the session, and its answer goes out before "third" starts.
            finish.set()
            await until(lambda: all(w.finished() for w in world.runner._session_state(KEY).persistent.turn_workers))
        return await send(chat_id, content, *args, **kwargs)

    if moment == "settling":
        monkeypatch.setattr(adapter, "settle_messages", slow_settle)
    if moment == "rewinding":
        monkeypatch.setattr(SessionDB, "rewind_to_message", slow_rewind)
    if moment in ("ending", "telling", "failing"):
        monkeypatch.setattr(adapter, "send", slow_send)
    broken = AsyncMock(side_effect=RuntimeError("broken"))
    if moment == "failing":
        monkeypatch.setattr(world.runner, "_handle_reset_command", broken)
    for message_id, text in ((third, "third"), (fourth, "fourth")):
        world.discord.send(message_id, text)
        await until(lambda: world.runner._find_queued_copy_by_message_id(KEY, message_id, adapter))
    world.discord.edit(second, "changed")
    await until(lambda: not world.runner._is_session_running(KEY))
    if moment != "ending":
        finish.set()
        await until(reached.is_set)
    posted = len(world.discord.posts)
    world.discord.send(stop, command)
    await until(lambda: len(world.discord.posts) > posted or broken.called)
    go.set()
    finish.set()
    await world.says("answer to fourth")
    await until(lambda: any(text.startswith(TAKEN) for text in world.discord.texts))
    await world.idle()
    cut = moment not in ("ending", "settling")
    kept = ["first"] if cut else ["first", "second"]
    if command == "/new" and moment != "failing":
        kept = []
    assert [text for text in world.discord.texts if "edited message" in text] == [
        *([DONE] if moment in ("telling", "failing") else []), TAKEN_CUT if cut else TAKEN]
    assert world.model.asked[2:] == [[*kept, "third"], [*kept, "third", "fourth"]]
    assert "too late" not in world.discord.texts
    if moment == "failing":
        return  # recovery runs the /new that failed again, which ends this conversation
    world.discord.post(fifth, "fifth")
    await world.restart()
    await world.says("answer to fifth")
    await asyncio.sleep(1)
    assert world.model.asked[4:] == [[*kept, "third", "fourth", "fifth"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("busy", [False, True], ids=["idle", "replying"])
async def test_an_edit_during_a_restart_is_applied_once(world, busy):
    await world.say(("10", "first"))
    finish = await world.hold({"content": "too late"}) if busy else None
    if not busy:
        await world.say(("11", "second"))
    old = world.runner
    old._draining = old._restart_requested = old._restart_task_started = True
    old._overlap_restart_successor_started = True
    if busy:
        await world.add_gateway()
        finish.set()
    world.discord.edit("11", "changed")
    if not busy:
        await until(lambda: world.hub.router.undelivered)
        assert world.history == ["first", "second"]
        await world.add_gateway()
    await world.says("answer to changed")
    assert world.model.asked[-1] == world.history == ["first", "changed"]
    assert world.discord.texts.count(DONE) == world.discord.texts.count("answer to changed") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("successor", ["not-attached", "not-ready", "ready"])
@pytest.mark.parametrize("command", ["", "/stop", "/new"])
async def test_an_edit_during_a_restart_stops_the_old_reply(world, monkeypatch, successor, command):
    # Follow-ups wait instead of steering.
    monkeypatch.setattr(GatewayRunner, "_agent_has_active_subagents", staticmethod(lambda _agent: True))
    await world.say(("10", "first"))
    finish = await world.hold({"content": "too late"})
    old, adapter = world.gateways[0].runner, world.gateways[0].adapter
    old._draining = old._restart_requested = old._restart_task_started = True
    old._overlap_restart_successor_started = True
    if successor != "not-attached":
        await world.add_gateway()
    if successor == "ready":
        adapter.mark_overlap_successor_ready()
    drained = asyncio.create_task(old._await_active_work_before_restart())
    world.discord.edit("11", "changed")
    await until(lambda: not old._is_session_running(KEY))
    for message_id, text in (("12", "third"), ("13", "fourth")):  # the old reply can still write, so these wait
        world.discord.send(message_id, text)
        await until(lambda: old._find_queued_copy_by_message_id(KEY, message_id, adapter))
    assert len(world.model.asked) == 2 and not drained.done()
    if command:
        send = adapter.send

        async def slow_send(*args, **kwargs):  # the command's answer goes out before "third" starts
            finish.set()
            await until(lambda: all(w.finished() for w in old._session_state(KEY).persistent.turn_workers))
            return await send(*args, **kwargs)

        monkeypatch.setattr(adapter, "send", slow_send)
        world.discord.send("14", command)
        await until(lambda: any(text.startswith(TAKEN) for text in world.discord.texts))
    finish.set()
    await drained
    await adapter.disconnect()  # whatever the old gateway still has is lost
    if successor == "not-attached":
        await world.add_gateway()
    await world.says("answer to fourth")
    kept = {"": ["first", "changed"], "/stop": ["first", "second"], "/new": []}[command]
    assert world.model.asked[2:] == [
        *([] if command else [kept]), [*kept, "third"], [*kept, "third", "fourth"]]
    texts = world.discord.texts
    assert "too late" not in texts and texts.count(DONE) == (not command) and texts.count(TAKEN) == bool(command)


@pytest.mark.asyncio
@pytest.mark.parametrize("busy", [False, True], ids=["idle", "replying"])
async def test_an_edit_that_a_restart_leaves_nobody_to_run_removes_nothing(world, busy):
    await world.say(("10", "first"))
    finish = await world.hold({"content": "answer to second"})
    if not busy:
        finish.set()
        await world.idle()
    world.runner._draining = world.runner._restart_requested = world.runner._restart_task_started = True
    world.discord.edit("11", "changed")
    await world.says("⏳ Gateway is restarting and is not accepting new work right now.")
    finish.set()
    await world.idle()
    assert world.history == ["first", "second"] and len(world.model.asked) == 2
    assert world.discord.texts.count("answer to second") == 1 and DONE not in world.discord.texts


@pytest.fixture
def ids(monkeypatch):
    """Turns on the recovery of messages a restart left unanswered. It looks at recent ones only."""
    monkeypatch.setenv("DISCORD_MISSED_MESSAGE_BACKFILL", "true")
    monkeypatch.setenv("DISCORD_MISSED_MESSAGE_BACKFILL_CHANNELS", "42")
    now = discord.utils.time_snowflake(discord.utils.utcnow())
    return [str(now + step) for step in range(6)]


async def stopped_reply(world, message_id, stop):
    finish = await world.hold({"content": "too late"}, message_id)
    world.discord.send(stop, "/stop")
    await until(lambda: not world.runner._is_session_running(KEY))
    finish.set()
    await until(lambda: all(w.finished() for w in world.runner._session_state(KEY).persistent.turn_workers))


@pytest.mark.asyncio
@pytest.mark.parametrize("removed_by", ["undo", "edit"])
async def test_a_restart_does_not_run_a_removed_message_again(world, ids, removed_by):
    """A stopped reply leaves its message unanswered, and recovery after a restart runs those."""
    first, removed, stop, undo, missed, _ = ids
    await world.say((first, "first"))
    if removed_by == "undo":
        await stopped_reply(world, removed, stop)
        world.runner.session_store.mark_resume_pending(KEY)
        world.discord.send(undo, "/undo")
        await until(lambda: any("Undid 1 turn" in text for text in world.discord.texts))
        assert world.history == ["first"]
    else:
        finish = await world.hold({"content": "too late"}, removed)
        world.discord.edit(first, "changed")
        await until(lambda: world.discord.prompts)
        world.discord.click("Approve Once")
        finish.set()
        await world.says("answer to changed")
    await until(lambda: not world.runner._is_session_running(KEY))
    assert not world.hub.router.undelivered  # the next hub process has nothing to replay
    world.discord.post(missed, "third")
    await world.restart()
    assert world.runner._schedule_resume_pending_sessions() == 0
    await world.says("answer to third")
    assert world.model.asked[-1] == ["first" if removed_by == "undo" else "changed", "third"]
    assert not any("second" in turns for turns in world.model.asked[2:])


@pytest.mark.asyncio
@pytest.mark.parametrize("removed_by", ["undo", "edit"])
async def test_a_crash_while_messages_are_removed_runs_none_of_them_again(world, monkeypatch, ids, removed_by):
    first, removed, stop, undo, last, _ = ids
    await world.say((first, "first"))
    await stopped_reply(world, removed, stop)
    steps = []

    def dies_after_the_first(step):
        def run(*args, **kwargs):
            steps.append(step)
            if len(steps) > 1:
                raise asyncio.CancelledError
            return step(*args, **kwargs)
        return run

    with monkeypatch.context() as crash:
        crash.setattr(SessionDB, "rewind_to_message", dies_after_the_first(SessionDB.rewind_to_message))
        crash.setattr(DiscordHubClientAdapter, "settle_messages",
                      dies_after_the_first(DiscordHubClientAdapter.settle_messages))
        if removed_by == "undo":
            world.discord.send(undo, "/undo")
        else:
            world.discord.edit(first, "changed")
            await until(lambda: world.discord.prompts)
            world.discord.click("Approve Once")
        await until(lambda: len(steps) == 2)
    await world.restart()
    if removed_by == "undo":  # it was not answered, so it runs again
        await until(lambda: any("Undid 1 turn" in text for text in world.discord.texts))
    else:
        await until(lambda: len(world.discord.prompts) == 2)
        world.discord.click("Approve Once")
        await world.says("answer to changed")
    await world.say((last, "third"))
    expected = [["first", "third"]] if removed_by == "undo" else [["changed"], ["changed", "third"]]
    assert world.model.asked[2:] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("removed_by", ["undo", "edit"])
async def test_a_rewind_that_fails_leaves_its_messages_to_recovery(world, monkeypatch, ids, removed_by):
    first, unanswered, stop, undo, _, _ = ids
    await world.say((first, "first"))
    await stopped_reply(world, unanswered, stop)
    broken = Mock(side_effect=RuntimeError("database is locked"))
    with monkeypatch.context() as failing:
        failing.setattr(SessionDB, "rewind_to_message", broken)
        if removed_by == "undo":
            world.discord.send(undo, "/undo")
        else:
            world.discord.edit(first, "changed")
            await until(lambda: world.discord.prompts)
            world.discord.click("Approve Once")
            await world.says(NOT_RUN)
        await until(lambda: broken.called)
        await world.idle()
    await world.restart()
    await world.says("answer to second")


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["failed", "died", "resumed", "retried", "stopped"])
async def test_an_edited_message_counts_as_unanswered_until_its_rerun_is(world, monkeypatch, ids, ending):
    first, second, third, stop, retry, missed = ids
    await world.say((first, "first"), (second, "second"), (third, "third"))
    # The turn of a gateway that died is a thread of this process.
    monkeypatch.setattr("hermes_state._compression_lock_holder_process_is_dead", lambda _holder: True)
    with monkeypatch.context() as patched:
        if ending == "failed":
            patched.setattr(world.runner, "_handle_message_with_agent", AsyncMock(side_effect=RuntimeError("broken")))
        else:
            world.held.append(Held({"content": "too late"}))
            world.model.script.append(world.held[-1])
        world.discord.edit(second, "changed")
        await until(lambda: world.discord.prompts)
        world.discord.click("Approve Once")
        await world.says(DONE)
        await (world.idle() if ending == "failed" else until(world.held[-1].started.is_set))
    if ending in ("retried", "stopped"):
        world.discord.send(stop, "/stop")
        await world.idle()
        world.held[-1].finish.set()
        await until(lambda: all(w.finished() for w in world.runner._session_state(KEY).persistent.turn_workers))
    if ending == "retried":
        world.discord.send(retry, "/retry")
        await world.says("answer to changed")
        await world.idle()
    before = len(world.model.asked)
    if ending == "resumed":
        world.runner.session_store.mark_resume_pending(KEY, "restart_interrupted")
    await world.restart(starting=ending == "resumed")
    if ending == "resumed":
        assert world.runner._schedule_resume_pending_sessions() == 1
        await world.runner._finish_startup_restore()
    elif ending != "stopped":
        await world.says("answer to changed")
    await asyncio.sleep(1)
    await world.idle()
    asked = world.model.asked[before:]
    assert asked == ([] if ending in ("retried", "stopped") else [["first", "changed"]])
    world.discord.post(missed, "fourth")
    await world.restart()
    await world.says("answer to fourth")
    await asyncio.sleep(1)
    assert world.model.asked[before + len(asked):] == [["first", "changed", "fourth"]]


@pytest.mark.asyncio
async def test_a_rerun_that_keeps_failing_is_not_tried_forever(world, monkeypatch, ids):
    monkeypatch.setenv("DISCORD_MISSED_MESSAGE_BACKFILL_MAX_ATTEMPTS", "1")
    first = ids[0]
    await world.say((first, "first"))
    broken = AsyncMock(side_effect=RuntimeError("broken"))
    monkeypatch.setattr(GatewayRunner, "_handle_message_with_agent", broken)
    world.discord.edit(first, "changed")
    await until(lambda: broken.await_count == 1)
    await world.idle()
    await world.restart()
    await until(lambda: broken.await_count == 2)
    await world.idle()
    await world.restart()
    await asyncio.sleep(1)
    assert broken.await_count == 2
