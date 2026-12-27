"""A draining gateway hands new work to the newest gateway, also after its direct successor exited.

Incident: gateway B restarted into C, C restarted into D and exited. B was still finishing a
turn, forgot its dead successor, and from then on answered watch notifications and messages
with the restart refusal although D was attached and serving.

Every gateway here attaches over the real hub socket, with a real ``GatewayRunner`` and hub
client. B is this process; the others borrow the PIDs of sleeping helpers started later, so
liveness and process age are real. Only the platform connection and the agent turn are replaced.
"""

import asyncio
import os
import queue
import subprocess
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.overlap_restart import watch_successor
from gateway.platforms.base import BasePlatformAdapter, SendResult
from gateway.platforms.event import MessageEvent
from gateway.run import GatewayRunner
from gateway.run_drain_queue import serialize_drain_event
from gateway.session import SessionSource, build_session_key
from gateway.status import get_process_start_time
from hermes_cli.active_sessions import SESSION_NOT_OWNED, ActiveSessionRefusal
from plugins.platforms.discord.hub import DiscordHubServer, _token_key
from plugins.platforms.discord.hub_client import DiscordHubClientAdapter
from plugins.platforms.matrix.hub_client import MatrixHubClientAdapter
from tools.process_registry_notifications import format_process_notification

pytestmark = pytest.mark.asyncio
CLIENTS = {Platform.DISCORD: DiscordHubClientAdapter, Platform.MATRIX: MatrixHubClientAdapter}


class World:
    """One hub, one chat, and the gateways that were started one after the other."""

    def __init__(self, platform, socket_path, home, monkeypatch):
        self.platform, self.home, self.monkeypatch = platform, home, monkeypatch
        self.source = SessionSource(platform=platform, chat_id="42", chat_type="dm", user_id="7")
        self.key = build_session_key(self.source)
        self.server = server = DiscordHubServer(socket_path)
        self.turns, self.refusals, self.helpers, self.tasks, self.gateways = [], [], [], [], []

        async def discord_transport(*_args, **_kwargs):
            server._adapters[_token_key("fake-token")] = AsyncMock(
                **{"stop_typing.return_value": None})  # the hub answers in JSON

        server._attach_adapter = discord_transport
        server.matrix.attach = AsyncMock(return_value=("key", server.matrix.router_for("key")))
        self.router = server.router if platform is Platform.DISCORD else server.matrix.router

    def helper(self):
        self.helpers.append(subprocess.Popen(["sleep", "600"]))
        return self.helpers[-1].pid

    def spawn(self, name, predecessor=None, *, pid=None, home=None, start_time=None):
        """Start a gateway. With a predecessor the hub attests it as that gateway's successor."""
        pid, home = pid or self.helper(), str(home or self.home)
        if predecessor is not None:
            self.server._successors.record_spawn(pid, home, predecessor.pid)
        self.gateways.append(Gateway(self, name, pid, {
            "gateway_pid": pid, "gateway_home": home,
            "gateway_start_time": start_time or get_process_start_time(pid),
            **({"overlap_predecessor_pid": predecessor.pid} if predecessor else {}),
        }))
        return self.gateways[-1]

    async def busy_b(self):
        """B runs a turn that ends when the test lets it."""
        b = await self.spawn("B", pid=os.getpid()).attach()
        b.turn_may_end.clear()
        await self.user_message("long job")
        await self.until(lambda: self.turns)
        return b

    async def draining_b(self, busy=False):
        """B drains for a restart and its successor C is attached; no watcher runs yet."""
        b = await (self.busy_b() if busy else self.spawn("B", pid=os.getpid()).attach())
        c = await self.spawn("C", b).attach()
        b.drain(c)
        return b, c

    async def user_message(self, text, message_id="1001", **fields):
        await self.router.route(self.key, serialize_drain_event(self.key, MessageEvent(
            text=text, source=self.source, message_id=message_id, **fields)))

    def watch_event(self, output):
        return {"type": "watch_match", "session_id": "proc-1", "pattern": "READY", "output": output,
                "suppressed": 0, "session_key": self.key, "platform": self.platform.value,
                "chat_type": "dm", "chat_id": "42", "user_id": "7", "message_id": "1001"}

    def received(self):
        """Who ran what; a notification counts by its last line, the matched output."""
        return [(name, text.rstrip("]").split("\n")[-1]) for name, text in self.turns]

    async def until(self, condition):
        try:
            async with asyncio.timeout(10):
                while not condition():
                    await asyncio.sleep(0.01)
        except TimeoutError:
            pytest.fail(f"ran: {self.received()}, refused by: {self.refusals}, "
                        f"held by the hub: {len(self.router.undelivered)}", pytrace=False)


class Gateway:
    """One gateway process: a real runner behind a real hub client."""

    def __init__(self, world, name, pid, attachment):
        self.world, self.name, self.pid, self.attachment = world, name, pid, attachment
        self.turn_may_end = asyncio.Event()
        self.turn_may_end.set()
        self.runner = runner = GatewayRunner(GatewayConfig(sessions_dir=world.home / name))
        self.adapter = adapter = CLIENTS[world.platform](PlatformConfig(
            enabled=True, token="fake-token", typing_indicator=False,
            extra={"homeserver": "https://matrix.example", "user_id": "@bot:matrix.example"}))
        runner._running, runner._busy_input_mode = True, "queue"
        runner._is_user_authorized = lambda _source: True
        runner._run_post_turn_hooks = AsyncMock()
        runner.adapters = {world.platform: adapter}

        async def turn(event, source, session_key, _generation):
            while event is not None:
                world.turns.append((name, event.text))
                runner._session_state(session_key).turn.agent = MagicMock()
                await self.turn_may_end.wait()
                event, _text = await runner._run_agent_drain_pending({}, adapter, source, session_key)
            return "answer"

        async def send(*_args, **kwargs):
            if "not accepting" in kwargs["content"]:
                world.refusals.append(name)
            return SendResult(success=True, message_id="900")

        runner._handle_message_with_agent = turn
        adapter._socket_path, adapter.gateway_runner, adapter.send = world.server.socket_path, runner, send
        adapter.on_processing_start = adapter.on_processing_complete = AsyncMock()
        adapter.spawn_overlap_successor = AsyncMock(return_value=None)
        adapter.set_message_handler(runner._handle_message)
        adapter.set_busy_session_handler(runner._handle_active_session_busy_message)

    async def attach(self):
        for module in ("gateway.overlap_restart", "plugins.platforms.matrix.hub_client"):
            self.world.monkeypatch.setattr(f"{module}.overlap_attachment", lambda: self.attachment)
        assert await self.adapter.connect()
        return self

    def drain(self, successor):
        runner = self.runner
        runner._draining = runner._restart_requested = runner._restart_task_started = True
        runner._overlap_restart_successor_started = True
        runner._overlap_restart_successor_pid = successor.pid
        self.adapter.mark_overlap_successor_ready()

    async def exit(self):
        helper = next(item for item in self.world.helpers if item.pid == self.pid)
        helper.kill()
        helper.wait()
        await self.adapter.disconnect()
        await self.world.until(lambda: self.adapter._generation_id not in self.world.router._clients)

    def start_watcher(self):
        self.world.tasks.append(asyncio.create_task(watch_successor(
            self.runner, via_service=False, poll_seconds=0.02, backoff=(0.02,))))

    async def watch(self):
        """Run B's successor watcher until it noticed the exit of the direct successor."""
        self.start_watcher()
        await self.world.until(lambda: self.runner._overlap_restart_successor_pid is None)

    async def notify(self, output):
        pending = queue.Queue()
        pending.put(self.world.watch_event(output))
        await self.runner._drain_watch_notifications(pending)
        assert pending.empty()

    async def complete(self, output):
        event = {**self.world.watch_event(output), "type": "completion", "exit_code": 0}
        assert await self.runner._enqueue_process_completion_notification(
            format_process_notification(event), event)

    def parked(self):
        return len(self.runner._session_state(self.world.key).conversation.queued_events)


@pytest_asyncio.fixture(params=CLIENTS, ids=lambda platform: platform.value)
async def world(request, short_af_unix_path, tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr("gateway.run._hermes_home", home)
    monkeypatch.setattr("hermes_cli.lifecycle.invoke_hook", lambda *_a, **_k: [])
    monkeypatch.setattr("hermes_cli.goal_intent.evaluate_goal_intent",
                        lambda text, *_a, **_k: {"label": "chat", "message": text})
    monkeypatch.setattr("plugins.platforms.discord.hub._socket_peer_pid", lambda _writer: None)
    world = World(request.param, short_af_unix_path, home, monkeypatch)
    await world.server.start()
    yield world
    for task in world.tasks:
        task.cancel()
    await asyncio.gather(*world.tasks, return_exceptions=True)
    for gateway in world.gateways:
        gateway.turn_may_end.set()
        # The Discord client's own override asks the hub's (here fake) transport to do this.
        await BasePlatformAdapter.cancel_background_tasks(gateway.adapter)
        await gateway.adapter.disconnect()
        if (executor := getattr(gateway.runner, "_executor", None)) is not None:
            executor.shutdown(wait=True, cancel_futures=True)
    await world.server.stop()
    for helper in world.helpers:
        helper.kill()
        helper.wait()


@pytest.mark.parametrize("noticed", [True, False], ids=["watcher-noticed", "before-the-watcher"])
async def test_new_work_reaches_the_newest_gateway_after_the_direct_successor_exited(world, noticed):
    b, c = await world.draining_b()
    await world.spawn("D", c).attach()
    await c.exit()
    if noticed:
        await b.watch()

    # Several events answer to the same user message, as in a long-running watch.
    for count, (report, output) in enumerate(
            ((b.notify, "first"), (b.notify, "second"), (b.complete, "built")), start=1):
        await report(output)
        await world.until(lambda: len(world.turns) == count)
    await world.user_message("ship it", message_id="1002")
    await world.until(lambda: len(world.turns) == 4)

    assert world.received() == [("D", "first"), ("D", "second"), ("D", "built"), ("D", "ship it")]
    assert (world.refusals, world.router.undelivered) == ([], [])
    b.adapter.spawn_overlap_successor.assert_not_awaited()  # D already is the replacement


async def test_without_a_newer_gateway_a_notification_waits_for_the_next_one(world):
    b, c = await world.draining_b()
    x = await world.spawn("X", c, home=world.home.parent / "other-home").attach()
    await c.exit()
    await b.watch()

    await b.notify("result")
    await world.until(lambda: b.parked() == 1)
    await x.exit()  # a message from the platform names no home, so X would get it
    await world.user_message("anyone there?", message_id="1002")
    await world.until(lambda: world.refusals)

    assert (world.refusals, world.turns, world.router.undelivered) == (["B"], [], [])
    assert b.adapter.spawn_overlap_successor.await_count  # nothing of this home replaces C yet

    await world.spawn("D", b).attach()
    await world.until(lambda: world.turns)
    assert (world.received(), b.parked(), world.router.undelivered) == ([("D", "result")], 0, [])


@pytest.mark.parametrize("bystander", ["older", "other-home"])
async def test_work_waits_for_a_starting_gateway_instead_of_taking_a_wrong_one(world, bystander):
    wrong = (world.spawn("A", start_time=1) if bystander == "older"
             else world.spawn("X", home=world.home.parent / "other-home"))
    await wrong.attach()
    b, c = await world.draining_b()
    d = world.spawn("D", c)
    await c.exit()
    await b.watch()

    await b.notify("result")
    await world.until(lambda: world.router.undelivered)
    await world.user_message("ship it", message_id="1002")
    await world.until(lambda: len(world.router.undelivered) == 2)
    await b.adapter.disconnect()
    await world.router.replay_undelivered()  # the sender is gone; the wrong gateway still is wrong
    assert (world.turns, wrong.parked(), world.refusals) == ([], 0, [])

    await d.attach()
    await world.until(lambda: len(world.turns) == 2)
    assert world.received() == [("D", "result"), ("D", "ship it")]
    assert world.router.undelivered == []


async def test_a_busy_chat_stays_with_the_gateway_running_its_turn(world):
    b, c = await world.draining_b(busy=True)
    await world.spawn("D", c).attach()
    await c.exit()
    await b.watch()

    await world.user_message("one more thing", message_id="1002")
    await world.until(lambda: world.key in b.adapter._pending_messages)
    await b.notify("result")
    await world.until(lambda: b.parked() == 1)
    assert (world.received(), world.refusals) == ([("B", "long job")], [])

    # The turn is over: what it did not consume belongs to the newest gateway, in order.
    b.turn_may_end.set()
    await world.until(lambda: len(world.turns) == 3)
    assert world.received()[1:] == [("D", "one more thing"), ("D", "result")]
    assert (world.refusals, world.router.undelivered) == ([], [])


async def test_a_plugin_event_for_a_busy_chat_waits_for_the_next_gateway(world):
    b, c = await world.draining_b(busy=True)
    await c.exit()
    await b.watch()
    await world.user_message("built", "1002", internal=True, allow_gateway_control=False)
    await world.until(lambda: b.parked() == 1)

    await world.spawn("D", b).attach()
    b.turn_may_end.set()
    await world.until(lambda: len(world.turns) == 2)
    assert (world.received()[1:], world.refusals) == ([("D", "built")], [])


async def test_work_returned_to_a_busy_gateway_moves_forward_again(world):
    b, c = await world.draining_b(busy=True)
    c.runner._overlap_successor_pending, c.runner._overlap_predecessor_pid = True, b.pid
    # All gateways here share one process, so B's lease alone would not stop C.
    claim = c.runner._claim_active_session_slot
    c.runner._claim_active_session_slot = lambda *args: (
        claim(*args) if b.turn_may_end.is_set() else (None, ActiveSessionRefusal("", SESSION_NOT_OWNED)))

    world.router._owners.clear()  # a restarted hub does not know who runs the chat
    await world.user_message("one more thing", message_id="1002")
    await world.until(lambda: world.key in b.adapter._pending_messages)
    b.start_watcher()
    b.turn_may_end.set()
    await world.until(lambda: len(world.turns) == 2)
    assert world.received()[1:] == [("C", "one more thing")]
    assert (world.refusals, world.router.undelivered) == ([], [])


async def test_a_restart_hands_over_what_its_last_turn_left_before_it_stops(world):
    b = await world.busy_b()
    c = await world.spawn("C", b).attach()
    b.adapter.spawn_overlap_successor.return_value = c.pid
    b.adapter.wait_for_overlap_successor = AsyncMock()
    left = []
    b.runner.stop = AsyncMock(side_effect=lambda **_: left.append(b.parked()))

    b.runner.request_restart()
    await world.user_message("one more thing", message_id="1002")
    await world.until(lambda: world.key in b.adapter._pending_messages)
    b.turn_may_end.set()
    await b.runner._restart_task
    world.tasks.append(b.runner._overlap_successor_watch_task)

    await world.until(lambda: len(world.turns) == 2)
    assert (left, world.received()[1:]) == ([0], [("C", "one more thing")])
