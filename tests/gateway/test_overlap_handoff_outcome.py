"""One Discord message, two gateway generations: only the one that runs the turn finishes it.

Incident: a draining gateway handed a message back to the shared hub, then reported the
handler's empty reply as SUCCESS. The hub added the tick, the recovery row said
``responded`` before any turn had started, and Goal Intent was classified by the sender
as well as by the receiver.

The tests drive the production path: hub router, hub-side ``DiscordAdapter`` with its
recovery DB, hub client adapters and real ``GatewayRunner`` pipelines. Only the socket,
Discord's HTTP API, the classifier's HTTP call and the agent turn are replaced.
"""

import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms.base import SendResult
from gateway.platforms.event import MessageEvent, MessageType, ProcessingOutcome
from gateway.run_drain_queue import serialize_drain_event
from gateway.session import SessionSource, build_session_key
from plugins.platforms.discord.adapter import DiscordAdapter
from plugins.platforms.discord.hub import DiscordHubServer, _token_key
from plugins.platforms.discord.hub_client import DiscordHubClientAdapter
from tests.gateway.test_overlap_successor_silent_occupancy import _install_live_lease

TOKEN = "fake-token"
MESSAGE_ID = "1001"
PREDECESSOR_PID = 4242
SOURCE = SessionSource(platform=Platform.DISCORD, chat_id="42", chat_type="dm", user_id="7")
KEY = build_session_key(SOURCE)


class Hub:
    """The hub process: real router, RPC dispatch, reactions and recovery DB."""

    def __init__(self, tmp_path):
        self.server = DiscordHubServer(tmp_path / "unused.sock")
        self.reactions, self.classified = [], []
        self.adapter = DiscordAdapter(PlatformConfig(
            enabled=True, token=TOKEN, extra={"missed_message_backfill": {"enabled": True}}))

        async def http_reaction(_channel_id, _message_id, _emoji):
            return None

        self.adapter._client = SimpleNamespace(
            user=SimpleNamespace(id=999),
            _connection=SimpleNamespace(self_id=999, http=SimpleNamespace(
                add_reaction=http_reaction, remove_own_reaction=http_reaction)))
        self.adapter.send = AsyncMock(return_value=SendResult(success=True, message_id="900"))

        async def add_reaction(emoji):
            self.reactions.append(emoji)

        self.server._adapters[_token_key(TOKEN)] = self.adapter
        self.server._raw_messages[f"{_token_key(TOKEN)}:{MESSAGE_ID}"] = SimpleNamespace(
            id=int(MESSAGE_ID), channel=SimpleNamespace(id=42),
            add_reaction=add_reaction, remove_reaction=AsyncMock())
        self.adapter._seed_discord_inbound_row(MESSAGE_ID, SOURCE, status="processing")

    async def receive(self, text, **sent):
        await self.server.router.route(KEY, serialize_drain_event(
            KEY, MessageEvent(text=text, source=SOURCE, message_id=MESSAGE_ID, **sent)))

    def recovery_row(self):
        return self.adapter._with_discord_recovery_db(lambda conn: tuple(conn.execute(
            "SELECT status, replied FROM discord_messages WHERE message_id=?", (MESSAGE_ID,),
        ).fetchone()))


class Generation:
    """One gateway process attached to the hub."""

    def __init__(self, name, hub, home, monkeypatch, turns):
        from gateway.run import GatewayRunner

        self.hub = hub
        self.outcomes = []
        self.runner = runner = GatewayRunner(GatewayConfig(sessions_dir=home / "sessions"))
        monkeypatch.setattr(runner, "_is_user_authorized", lambda _source: True)
        monkeypatch.setattr(runner, "_run_post_turn_hooks", AsyncMock())
        runner._running = True

        async def turn(event, _source, session_key, _generation):
            await runner._mark_durable_active_turn(event, session_key)
            state = runner._session_state(session_key)
            turns.append(SimpleNamespace(
                by=name, text=event.text, leased=state.turn.lease is not None,
                classified_first=session_key in runner._auto_goal_pending_slot()))
            return "answer"

        monkeypatch.setattr(runner, "_handle_message_with_agent", turn)
        self.adapter = adapter = DiscordHubClientAdapter(
            PlatformConfig(enabled=True, token=TOKEN, typing_indicator=False))
        adapter._generation_id, adapter._token_key = name, _token_key(TOKEN)
        adapter._writer, adapter._running = MagicMock(), True
        adapter.gateway_runner = runner
        adapter.set_message_handler(runner._handle_message)
        adapter.set_busy_session_handler(runner._handle_active_session_busy_message)
        runner.adapters = {Platform.DISCORD: adapter}
        client = SimpleNamespace(router=None, generation_id=name, platform="discord",
                                 processing_reactions={})

        async def call(method, params=None):
            params = json.loads(json.dumps(params or {}))
            return await hub.server._dispatch(client, method, params)

        adapter._call = call
        complete = adapter.on_processing_complete

        async def recording_complete(event, outcome):
            self.outcomes.append(outcome)
            await complete(event, outcome)

        monkeypatch.setattr(adapter, "on_processing_complete", recording_complete)

    def attach(self, *, pid=0):
        async def deliver(session_key, record):
            wire = json.loads(json.dumps({"session_key": session_key, "record": record}))
            task = asyncio.create_task(self.adapter._receive_event(wire))
            self.adapter._background_tasks.add(task)
            task.add_done_callback(self.adapter._background_tasks.discard)
        self.hub.server.router.attach(self.adapter._generation_id, deliver, gateway_pid=pid)
        return self

    def drain(self):
        """The restart window: admission closed, a successor spawned but not attached."""
        runner = self.runner
        runner._draining = runner._restart_requested = runner._restart_task_started = True
        runner._overlap_restart_successor_started = True
        return self

    def hold_running_turn(self):
        state = self.runner._session_state(KEY)
        state.turn.agent, state.turn.started_ts = MagicMock(), time.time()

    def hold_startup_restore(self):
        """The boot window in which inbound messages are parked, not dispatched."""
        self.runner._startup_restore_in_progress = True
        self.runner._startup_restore_queue, self.runner._startup_restore_tasks = [], []
        return self

    def resume_interrupted_session_during_next_admission(self):
        """A platform reconnect schedules the auto-resume while a user message is being admitted."""
        runner, start = self.runner, self.adapter.on_processing_start
        runner.session_store.get_or_create_session(SOURCE)
        runner.session_store.mark_resume_pending(KEY, reason="restart_interrupted")
        self.resumes_scheduled = 0

        async def on_start(event):
            if not self.resumes_scheduled:
                self.resumes_scheduled = runner._schedule_resume_pending_sessions(
                    platform=Platform.DISCORD)
            await start(event)

        self.adapter.on_processing_start = on_start
        return self

    def finished(self):
        """Everything this process and the hub recorded about the message so far."""
        return {"outcomes": self.outcomes, "reactions": self.hub.reactions,
                "recovery": self.hub.recovery_row(), "goal_intent": self.hub.classified}

    async def settle(self):
        for _ in range(20):
            tasks = {*self.adapter._background_tasks, *self.adapter._release_tasks,
                     *self.runner._background_tasks}
            pending = [task for task in tasks if not task.done()]
            if not pending:
                await asyncio.sleep(0)
                continue
            await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), 10)


@pytest.fixture
def world(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr("gateway.run._hermes_home", home)
    monkeypatch.setattr("hermes_cli.lifecycle.invoke_hook", lambda *_a, **_k: [])
    turns, generations = [], []
    hub = Hub(tmp_path)

    def classify(text, session_id, _platform, _on_attempt=None):
        hub.classified.append(text)
        return {"label": "chat", "message": text, "session_id": session_id}

    monkeypatch.setattr("hermes_cli.goal_intent.evaluate_goal_intent", classify)

    def generation(name):
        generations.append(Generation(name, hub, home, monkeypatch, turns))
        return generations[-1]

    yield SimpleNamespace(hub=hub, generation=generation, turns=turns)
    for item in generations:
        executor = getattr(item.runner, "_executor", None)
        if executor is not None:
            executor.shutdown(wait=True, cancel_futures=True)


NOT_FINISHED = {"outcomes": [ProcessingOutcome.DEFERRED], "reactions": [],
                "recovery": ("processing", 0), "goal_intent": []}


def answered(text, *earlier):
    return {"outcomes": [*earlier, ProcessingOutcome.SUCCESS], "reactions": ["✅"],
            "recovery": ("responded", 1), "goal_intent": [text]}


@pytest.mark.asyncio
@pytest.mark.parametrize("busy", [False, True], ids=["idle-session", "running-session"])
async def test_only_the_generation_that_runs_the_turn_finishes_the_message(world, busy):
    old = world.generation("old").attach().drain()
    if busy:
        old.hold_running_turn()

    await world.hub.receive("ship the release")
    await old.settle()

    assert len(world.hub.server.router.undelivered) == 1  # handed off, no successor yet
    assert old.finished() == NOT_FINISHED

    new = world.generation("new").attach()
    await world.hub.server.router.replay_undelivered()
    await new.settle()

    assert [(turn.by, turn.text) for turn in world.turns] == [("new", "ship the release")]
    assert new.finished() == answered("ship the release")
    assert world.hub.server.router.undelivered == []


@pytest.mark.asyncio
async def test_confirmed_handoff_settles_a_background_result(world):
    old, settled = world.generation("old").attach().drain(), []
    event = MessageEvent(text="background result", source=SOURCE, internal=True)
    event._gateway_replay_completion = settled.append

    await old.adapter.handle_message(event)
    await old.settle()

    assert len(world.hub.server.router.undelivered) == 1
    assert settled == [ProcessingOutcome.SUCCESS]


@pytest.mark.asyncio
@pytest.mark.parametrize("busy", [False, True], ids=["idle-session", "running-session"])
async def test_handed_off_slash_command_is_not_reported_as_answered(world, busy):
    old = world.generation("old").attach().drain()
    if busy:
        old.hold_running_turn()

    await world.hub.receive("/bg check the logs")
    await old.settle()

    assert len(world.hub.server.router.undelivered) == 1
    assert old.finished() == NOT_FINISHED


@pytest.mark.asyncio
async def test_plugin_rewritten_message_is_still_handed_off_not_answered(world, monkeypatch):
    monkeypatch.setattr("hermes_cli.lifecycle.invoke_hook", lambda name, **_k: (
        [{"action": "rewrite", "text": "rewritten"}] if name == "pre_gateway_dispatch" else []))
    old = world.generation("old").attach().drain()

    await world.hub.receive("original")
    await old.settle()

    retained = world.hub.server.router.undelivered
    assert [record["event"]["text"] for record in retained] == ["rewritten"]
    assert old.finished() == NOT_FINISHED


@pytest.mark.asyncio
async def test_successor_does_not_finish_a_message_it_returns_to_the_predecessor(world, monkeypatch):
    _install_live_lease(KEY, PREDECESSOR_PID, monkeypatch)
    returned = []

    async def predecessor_delivery(_session_key, record):
        returned.append(record["event"]["text"])

    router = world.hub.server.router
    router.attach("old", predecessor_delivery, gateway_pid=PREDECESSOR_PID)
    new = world.generation("new").attach(pid=1)
    new.runner._overlap_successor_pending = True
    new.runner._overlap_predecessor_pid = PREDECESSOR_PID

    await world.hub.receive("join the live turn")
    await new.settle()

    assert returned == ["join the live turn"]
    assert world.turns == []
    assert new.finished() == NOT_FINISHED


@pytest.mark.asyncio
@pytest.mark.parametrize("still_held", ["session", "lease"])
async def test_successor_never_gives_a_result_to_its_draining_predecessor(world, monkeypatch, still_held):
    """The old process still owns the session at the hub, or its lease, for a moment after it handed
    the result back. Given the result again, it would queue it behind a live turn and discard it."""
    received, settled, router = [], [], world.hub.server.router

    async def predecessor_delivery(_session_key, record):
        received.append(record["event"]["text"])

    router.attach("old", predecessor_delivery, gateway_pid=PREDECESSOR_PID)
    new = world.generation("new").attach(pid=1)
    if still_held == "lease":
        _install_live_lease(KEY, PREDECESSOR_PID, monkeypatch)
        new.runner._overlap_successor_pending = True
        new.runner._overlap_predecessor_pid = PREDECESSOR_PID
    else:
        await router.register(KEY, "old")
    event = MessageEvent(text="background result", source=SOURCE, internal=True)
    event._gateway_replay_completion = MagicMock(side_effect=settled.append, needs_turn=True)

    await new.adapter.handle_message(event)
    await new.settle()

    assert (received, world.turns) == ([], [])
    # Refused before admission, the watcher keeps its claim; afterwards the event hands it back.
    assert (event._gateway_accepted, settled) == (
        (True, [ProcessingOutcome.DEFERRED]) if still_held == "lease" else (False, []))


@pytest.mark.asyncio
@pytest.mark.parametrize("busy", [False, True], ids=["idle-session", "running-session"])
async def test_refused_handoff_keeps_the_notice_and_goal_intent(world, busy):
    old = world.generation("old").attach().drain()
    old.adapter.overlap_successor_attach_timeout = 0.03
    old.adapter.handoff_event = AsyncMock(return_value=False)
    if busy:
        old.hold_running_turn()

    await world.hub.receive("ship the release")
    await old.settle()

    assert "not accepting" in str(world.hub.adapter.send.await_args)
    assert old.finished() == {**NOT_FINISHED, "goal_intent": ["ship the release"]}


@pytest.mark.asyncio
async def test_goal_intent_is_parked_before_a_turn_kept_after_a_failed_return(world, monkeypatch):
    """The predecessor's lease vanishes mid-handoff: this process runs the turn after all."""
    _install_live_lease(KEY, PREDECESSOR_PID, monkeypatch)
    new = world.generation("new").attach()
    new.runner._overlap_successor_pending = True
    new.runner._overlap_predecessor_pid = PREDECESSOR_PID

    async def predecessor_exited(*_args, **_kwargs):
        from hermes_cli.active_sessions import _state_path, _write_entries
        _write_entries(_state_path(), [])
        return False

    new.adapter.handoff_event = predecessor_exited
    await world.hub.receive("carry on")
    await new.settle()

    assert [(turn.by, turn.classified_first) for turn in world.turns] == [("new", True)]
    assert new.finished() == answered("carry on")


@pytest.mark.asyncio
async def test_reply_consumed_by_the_draining_process_keeps_goal_intent(world):
    """An answer to this process's own prompt is never handed off, so it is finished here."""
    old = world.generation("old").attach().drain()
    old.runner._session_state(KEY).persistent.update_prompt_pending = True

    await world.hub.receive("keep my changes")
    await old.settle()

    assert world.hub.server.router.undelivered == []
    assert old.finished() == answered("keep my changes")


@pytest.mark.asyncio
async def test_message_parked_during_startup_restore_is_classified_once(world):
    """The replay pre-claims its own session slot; that claim must not make it look busy."""
    new = world.generation("new").attach().hold_startup_restore()
    await world.hub.receive("ship the release")
    await new.settle()
    assert new.finished() == NOT_FINISHED

    await new.runner._finish_startup_restore()
    await new.settle()

    assert [(turn.text, turn.leased) for turn in world.turns] == [("ship the release", True)]
    assert new.finished() == answered("ship the release", ProcessingOutcome.DEFERRED)


@pytest.mark.asyncio
async def test_command_parked_during_startup_restore_finishes_when_answered(world):
    """A replayed command starts no turn, so nothing downstream clears the parked marker."""
    new = world.generation("new").attach().hold_startup_restore()
    await world.hub.receive("/status")
    await new.settle()

    await new.runner._finish_startup_restore()
    await new.settle()

    world.hub.adapter.send.assert_awaited()
    assert new.finished() == {**answered("/status", ProcessingOutcome.DEFERRED), "goal_intent": []}


@pytest.mark.asyncio
@pytest.mark.parametrize("answered_in", [None, ("77", "77")], ids=["own-turn", "routed-turn"])
async def test_photo_joining_a_waiting_one_is_not_reported_as_answered(world, answered_in):
    """An album behind a running turn, whichever chat that turn answers in."""
    new = world.generation("new").attach()
    new.hold_running_turn()
    new.runner._session_state(KEY).turn.routed_from = answered_in
    photo = {"message_type": MessageType.PHOTO, "media_types": ["image/png"]}
    waiting = MessageEvent(text="", source=SOURCE, message_id="1000", media_urls=["/album/1.png"], **photo)
    new.adapter._pending_messages[KEY] = waiting

    await world.hub.receive("", media_urls=["/album/2.png"], **photo)
    await new.settle()

    assert waiting.media_urls == ["/album/1.png", "/album/2.png"]
    assert set(new.outcomes) == {ProcessingOutcome.DEFERRED}
    assert (world.hub.reactions, world.hub.recovery_row()) == ([], ("processing", 0))


@pytest.mark.asyncio
async def test_message_queued_behind_an_auto_resume_is_not_reported_as_answered(world):
    new = world.generation("new").attach().resume_interrupted_session_during_next_admission()
    await world.hub.receive("ship the release")
    await new.settle()

    assert new.resumes_scheduled == 1
    assert [turn.text for turn in world.turns] == ["", "ship the release"]
    *queued, final = new.outcomes
    assert (set(queued), final) == ({ProcessingOutcome.DEFERRED}, ProcessingOutcome.SUCCESS)
    assert world.hub.reactions == ["✅"]
    assert world.hub.recovery_row() == ("responded", 1)


@pytest.mark.asyncio
async def test_message_queued_behind_an_auto_resume_is_classified_once(world):
    """Each pass re-enters the pipeline with the same event, and its own turn still gets the decision."""
    new = world.generation("new").attach().resume_interrupted_session_during_next_admission()
    decisions = []

    async def turn_boundary(*, source, **_kwargs):
        decision = await new.runner._take_pending_auto_goal_decision(source)
        decisions.append(decision and decision["message"])

    new.runner._run_post_turn_hooks.side_effect = turn_boundary
    await world.hub.receive("ship the release")
    await new.settle()

    assert new.resumes_scheduled == 1
    assert [turn.text for turn in world.turns] == ["", "ship the release"]
    assert world.hub.classified == ["ship the release"]
    assert decisions[-1] == "ship the release"


@pytest.mark.asyncio
async def test_messages_keep_their_order_behind_an_auto_resume(world):
    """Also when one more arrives during a turn, while the last of them is not next in line yet."""
    new = world.generation("new").attach().resume_interrupted_session_during_next_admission()
    complete, later = new.adapter.on_processing_complete, MessageEvent(text="and the notes", source=SOURCE)
    waiting, turn = new.runner._session_state(KEY).conversation.queued_events, new.runner._handle_message_with_agent

    async def on_complete(event, outcome):
        await complete(event, outcome)
        if [queued.text for queued in waiting] == [""]:  # the resume waits, and so does the first message
            new.runner._enqueue_fifo(KEY, later, new.adapter)

    async def one_more_arrives(event, *args):
        if event.text == "ship the release":
            await new.adapter.handle_message(MessageEvent(text="then rest", source=SOURCE, message_id="1003"))
        return await turn(event, *args)

    new.adapter.on_processing_complete = on_complete
    new.runner._handle_message_with_agent = one_more_arrives
    await world.hub.receive("ship the release")
    await new.settle()

    assert [turn.text for turn in world.turns] == ["", "ship the release", "and the notes", "then rest"]
    assert waiting == []
