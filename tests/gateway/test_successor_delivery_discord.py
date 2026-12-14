"""Successor delivery during a restart window: Discord (shared hub transport).

The restart pipeline earns deletion of the predecessor-side drain queue only
if every transport routes NEW user messages away from a draining predecessor.
Discord attaches through the multi-generation hub: a new user message that
reaches the draining predecessor is returned to the hub (``handoff_event``) —
never queued on the predecessor and never silently dropped. This holds in the
PRE-ATTACH window too: the hub retains a handed-off record with no eligible
generation and replays it when the successor attaches, so a restart stays
invisible to the user. The durable drain snapshot stays as the crash-only
fallback — a hub that refuses every handoff past the successor-attach
deadline (hub died, connection gone).
"""

import asyncio
import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import MessageEvent, MessageType
from gateway.run_drain_queue import claimed_drain_queue_path, drain_queue_path
from gateway.session import SessionEntry, build_session_key
from plugins.platforms.discord.hub_client import DiscordHubClientAdapter
from tests.gateway.restart_test_helpers import (
    make_restart_runner,
    make_restart_source,
)



def _make_event(text: str):
    return MessageEvent(
        text=text,
        message_type=MessageType.TEXT,
        source=make_restart_source(platform=Platform.DISCORD),
        message_id="m-1",
    )


def _session_entry(source):
    return SessionEntry(
        session_key=build_session_key(source),
        session_id="sess-1",
        created_at=datetime.now(),
        updated_at=datetime.now(),
        platform=Platform.DISCORD,
        chat_type="dm",
        total_tokens=0,
    )


def _make_gate_runner(adapter):
    """Bare runner carrying a message through the real ``_handle_message``
    cold path to the authoritative drain gate (shape proven by
    test_restart_drain_gate.py), wired with the REAL Discord hub client."""
    runner, _wired = make_restart_runner(adapter=adapter, platform=Platform.DISCORD)
    runner.hooks = SimpleNamespace(
        emit=AsyncMock(),
        emit_collect=AsyncMock(return_value=[]),
        loaded_hooks=False,
    )
    runner.session_store = MagicMock()
    runner.session_store.get_or_create_session.return_value = _session_entry(
        make_restart_source(platform=Platform.DISCORD)
    )
    runner.session_store.load_transcript.return_value = []
    runner.session_store.has_any_sessions.return_value = True
    runner._session_db = MagicMock()
    runner._session_db.get_session_title.return_value = None
    runner._reasoning_config = None
    runner._provider_routing = {}
    runner._fallback_model = None
    runner._show_reasoning = False
    runner._set_session_env = lambda _context: None
    runner._should_send_voice_reply = lambda *_a, **_k: False
    runner._send_voice_reply = AsyncMock()
    runner._emit_gateway_run_progress = AsyncMock()
    runner._queued_events = {}
    runner._session_run_generation = {}
    runner._session_sources = {}
    runner._pending_native_image_paths_by_session = {}
    runner._background_task_counter = 0
    runner._service_tier = None
    runner._fast_mode_by_session = {}
    runner._goal_state_by_session = {}
    runner._goal_runs_in_progress = set()
    runner._goal_queued_by_session = set()
    runner._check_slash_access = lambda _source, _command: None
    runner._begin_session_run_generation = lambda _key: 1
    runner._peek_session_state = lambda _key: None
    runner._is_session_running = lambda _key: False
    return runner


def _hub_adapter(*, successor_ready: bool, router=None):
    adapter = DiscordHubClientAdapter(
        PlatformConfig(token="fake-token", typing_indicator=False)
    )
    handoffs = []

    async def fake_call(method, params=None):
        assert method == "handoff", f"unexpected hub RPC: {method}"
        handoffs.append(params or {})
        if router is not None:
            return await router.handoff(
                params["session_key"], adapter._generation_id,
                int(params["version"]), params["record"],
                target_pid=params.get("target_pid"),
                event_version=params.get("event_version"),
            )
        return True

    adapter._call = fake_call
    adapter._running = True
    if successor_ready:
        adapter.mark_overlap_successor_ready()
    return adapter, handoffs


@pytest.mark.asyncio
async def test_new_user_message_mid_drain_hands_off_to_successor_never_queues():
    """Successor attached: a new user message on the draining predecessor is
    returned to the hub for the successor to deliver — the predecessor's
    drain queue stays empty even in queue mode (the posture where the queue
    would otherwise claim it)."""
    adapter, handoffs = _hub_adapter(successor_ready=True)
    runner = _make_gate_runner(adapter)
    runner._draining = True
    runner._restart_requested = True
    runner._busy_input_mode = "queue"  # the queue would take it if handoff failed
    event = _make_event("run me in the successor")

    result = await runner._handle_message(event)

    assert result is None  # no ack from the predecessor: the successor owns it
    session_key = runner._session_key_for_source(event.source)
    assert len(handoffs) == 1
    assert handoffs[0]["session_key"] == session_key
    assert handoffs[0]["record"]["event"]["text"] == "run me in the successor"
    assert handoffs[0]["record"]["source"]["platform"] == "discord"
    assert not adapter._pending_messages  # nothing parked in-memory either
    assert not drain_queue_path().exists()


@pytest.mark.asyncio
async def test_pre_attach_message_parks_at_hub_and_reaches_the_successor():
    """Successor NOT yet attached (the overlap pre-attach window): the hub
    accepts the handoff anyway — it retains the record for the successor and
    replays it on attach — so the restart stays invisible: no drain-queue
    snapshot, no re-delivery banner, the successor handles the message
    directly once it attaches."""
    from plugins.platforms.discord.hub import DiscordSessionRouter

    router = DiscordSessionRouter()
    predecessor_received = []
    successor_received = []

    adapter, handoffs = _hub_adapter(successor_ready=False, router=router)
    router.attach(adapter._generation_id, lambda key, record: _record(
        predecessor_received, key, record))
    adapter.set_message_handler(AsyncMock())
    handler = adapter._message_handler
    runner = _make_gate_runner(adapter)
    runner._draining = True
    runner._restart_requested = True
    runner._busy_input_mode = "queue"
    event = _make_event("parked during the pre-attach window")
    session_key = runner._session_key_for_source(event.source)
    # Establish the session's hub version the way the delivering hub does: the
    # hub routes the original inbound delivery to the predecessor generation.
    assert await router.route(session_key, {
        "session_key": session_key, "event": {"text": "original delivery"},
    }) == adapter._generation_id
    adapter._session_versions[session_key] = predecessor_received[0][1]["_discord_hub_version"]

    result = await runner._handle_message(event)

    assert result is None  # the hub owns the event; the predecessor acks nothing
    assert len(handoffs) == 1
    handler.assert_not_called()  # the predecessor starts no turn for it
    assert not adapter._pending_messages
    assert not drain_queue_path().exists()
    assert len(predecessor_received) == 1  # the handoff never re-delivered to it
    assert len(router.undelivered) == 1  # parked at the hub, unacknowledged

    # The successor generation attaches later and claims the parked record.
    router.attach("successor-gen", lambda key, record: _record(
        successor_received, key, record))
    assert await router.replay_undelivered() == 1
    assert router.undelivered == []
    assert len(successor_received) == 1
    assert successor_received[0][0] == session_key
    assert successor_received[0][1]["event"]["text"] == "parked during the pre-attach window"

@pytest.mark.asyncio
async def test_real_restart_setup_pre_attach_window_keeps_cold_admission_open():
    """Regression: the REAL restart setup closed cold admission pre-attach.

    ``request_restart()`` latches ``_draining``/``_restart_task_started``
    synchronously, but the successor only exists after the async spawn
    completes. With nothing marking the in-flight spawn, the drain window
    read as successor-less and the cold gate answered 'not accepting new
    work' instead of parking the event at the hub for the successor that
    was provably on its way."""
    import os

    from plugins.platforms.discord.hub import DiscordSessionRouter

    router = DiscordSessionRouter()
    predecessor_received = []
    successor_received = []

    adapter, handoffs = _hub_adapter(successor_ready=False, router=router)
    router.attach(adapter._generation_id, lambda key, record: _record(
        predecessor_received, key, record))
    adapter.set_message_handler(AsyncMock())
    handler = adapter._message_handler

    spawn_entered = asyncio.Event()
    attach_gate = asyncio.Event()

    async def delayed_spawn(*, via_service=False, predecessor_pid=None):
        # Controlled delayed attachment: the successor exists only once the
        # test releases the gate. This process's own pid stays live, so the
        # successor watcher never respawns underneath the assertions.
        spawn_entered.set()
        await attach_gate.wait()
        return os.getpid()

    adapter.spawn_overlap_successor = delayed_spawn
    adapter.wait_for_overlap_successor = AsyncMock()
    adapter._last_overlap_successor_start_time = 1.0

    runner = _make_gate_runner(adapter)
    runner._busy_input_mode = "queue"
    runner.stop = AsyncMock()  # final process effects mocked; no live shutdown
    event = _make_event("probe")
    session_key = runner._session_key_for_source(event.source)
    # Establish the hub version as the delivering hub does.
    assert await router.route(session_key, {
        "session_key": session_key, "event": {"text": "original delivery"},
    }) == adapter._generation_id
    adapter._session_versions[session_key] = predecessor_received[0][1]["_discord_hub_version"]

    assert runner.request_restart() is True
    # The pending-successor marker is latched synchronously, inside the same
    # setup transaction that closes admission.
    assert runner._overlap_successor_spawning is True
    try:
        await asyncio.wait_for(spawn_entered.wait(), timeout=5.0)
        assert runner._draining is True
        assert runner._restart_task_started is True
        assert getattr(runner, "_overlap_restart_successor_started", False) is False

        # Actual cold admission inside the pre-attach window.
        result = await runner._handle_message(event)

        assert result is None  # no refusal: the hub owns the event
        assert len(handoffs) == 1
        assert handoffs[0]["session_key"] == session_key
        handler.assert_not_called()  # the predecessor starts no turn for it
        assert not drain_queue_path().exists()
        assert len(predecessor_received) == 1  # no re-delivery to the predecessor
        assert len(router.undelivered) == 1  # retained at the hub, unacknowledged

        # The delayed successor attaches; the spawn marker clears on completion.
        attach_gate.set()
        await asyncio.wait_for(runner._restart_task, timeout=5.0)
        assert runner._overlap_restart_successor_started is True
        assert runner._overlap_successor_spawning is False
        runner.stop.assert_awaited_once()

        # The attached successor claims the parked record exactly once.
        router.attach("successor-gen", lambda key, record: _record(
            successor_received, key, record))
        assert await router.replay_undelivered() == 1
        assert router.undelivered == []
        assert len(successor_received) == 1
        assert successor_received[0][0] == session_key
        assert successor_received[0][1]["event"]["text"] == "probe"
        assert await router.replay_undelivered() == 0
    finally:
        attach_gate.set()
        watch = getattr(runner, "_overlap_successor_watch_task", None)
        if watch is not None:
            watch.cancel()
        restart_task = getattr(runner, "_restart_task", None)
        if restart_task is not None and not restart_task.done():
            restart_task.cancel()

@pytest.mark.asyncio
async def test_non_overlap_restart_keeps_the_no_successor_refusal():
    """A legacy (``overlap=False``) restart spawns nothing: the pending marker
    stays clear and cold admission keeps the honest no-successor refusal —
    only the genuine overlap window opens the handoff."""
    adapter, handoffs = _hub_adapter(successor_ready=False)
    adapter.set_message_handler(AsyncMock())
    runner = _make_gate_runner(adapter)
    runner._busy_input_mode = "queue"
    runner.stop = AsyncMock()  # final process effects mocked; no live shutdown
    event = _make_event("probe")

    assert runner.request_restart(overlap=False) is True
    assert getattr(runner, "_overlap_successor_spawning", False) is False
    try:
        result = await runner._handle_message(event)

        assert isinstance(result, str) and "not accepting new work" in result
        assert handoffs == []
        assert not drain_queue_path().exists()
    finally:
        restart_task = getattr(runner, "_restart_task", None)
        if restart_task is not None and not restart_task.done():
            restart_task.cancel()

@pytest.mark.asyncio
async def test_stale_predecessor_handoff_reaches_successor_without_retry_storm():
    """Regression for the 2026-12-14 21:10 incident: the draining predecessor
    handed off the user's first message, the successor's new ownership
    advanced the hub session version past the predecessor's cache, and the
    predecessor's stale version then wedged every later handoff on the
    router's equality fence — retried forever with a ready successor, never
    routed. Each hub-delivered event carries its own delivery version
    (``event._hub_version``); fenced on THAT, every unserved follow-up routes
    to the successor exactly once, with no refusal and no retry storm."""
    from plugins.platforms.discord.hub import DiscordSessionRouter

    router = DiscordSessionRouter()
    predecessor_received = []
    successor_received = []

    adapter, handoffs = _hub_adapter(successor_ready=True, router=router)
    router.attach(adapter._generation_id, lambda key, record: _record(
        predecessor_received, key, record))
    adapter.set_message_handler(AsyncMock())
    handler = adapter._message_handler
    runner = _make_gate_runner(adapter)
    runner._draining = True
    runner._restart_requested = True
    runner._busy_input_mode = "queue"
    probe = _make_event("probe")
    session_key = runner._session_key_for_source(probe.source)

    # The predecessor owns the session; two follow-ups arrive while it is
    # draining, so the hub stamps their deliveries versions 2 and 3.
    assert await router.route(session_key, {
        "session_key": session_key, "event": {"text": "original delivery"},
    }) == adapter._generation_id
    router.attach("successor-gen", lambda key, record: _record(
        successor_received, key, record))
    assert await router.route(session_key, {
        "session_key": session_key, "event": {"text": "second"},
    }) == adapter._generation_id
    assert await router.route(session_key, {
        "session_key": session_key, "event": {"text": "third"},
    }) == adapter._generation_id
    adapter._session_versions[session_key] = 3

    second = _make_event("second")
    second._hub_version = 2  # stamped by the hub on delivery
    third = _make_event("third")
    third._hub_version = 3

    # Bounded: before the fix the second handoff's stale version retries
    # forever against a ready successor.
    assert await asyncio.wait_for(runner._handle_message(second), 5) is None
    assert await asyncio.wait_for(runner._handle_message(third), 5) is None

    assert [record["event"]["text"] for _, record in successor_received] == [
        "second", "third",
    ]
    assert [params["event_version"] for params in handoffs] == [2, 3]
    assert len(handoffs) == 2  # no retry storm after the version advanced
    handler.assert_not_called()
    assert not adapter._pending_messages
    assert not drain_queue_path().exists()
    assert len(predecessor_received) == 3  # handoffs never re-delivered to it


@pytest.mark.asyncio
async def test_handoff_still_routes_after_successor_session_cleanup():
    """Regression for the successor-cleanup wedge: the successor's NORMAL
    idle-session cleanup unregisters hub ownership. A still-draining
    predecessor whose later handoff arrives after that cleanup must keep
    routing — cleanup must not recreate the permanent
    not-accepting-new-work refusal. Drives the real client path:
    ``_handle_message`` → overlap handoff → hub router."""
    from plugins.platforms.discord.hub import DiscordSessionRouter

    router = DiscordSessionRouter()
    predecessor_received = []
    successor_received = []

    adapter, handoffs = _hub_adapter(successor_ready=True, router=router)
    router.attach(adapter._generation_id, lambda key, record: _record(
        predecessor_received, key, record))
    adapter.set_message_handler(AsyncMock())
    handler = adapter._message_handler
    runner = _make_gate_runner(adapter)
    runner._draining = True
    runner._restart_requested = True
    runner._busy_input_mode = "queue"
    probe = _make_event("probe")
    session_key = runner._session_key_for_source(probe.source)

    # The predecessor owns the session; two follow-ups arrive while it drains.
    assert await router.route(session_key, {
        "session_key": session_key, "event": {"text": "original delivery"},
    }) == adapter._generation_id
    router.attach("successor-gen", lambda key, record: _record(
        successor_received, key, record))
    assert await router.route(session_key, {
        "session_key": session_key, "event": {"text": "second"},
    }) == adapter._generation_id
    assert await router.route(session_key, {
        "session_key": session_key, "event": {"text": "third"},
    }) == adapter._generation_id
    adapter._session_versions[session_key] = 3

    second = _make_event("second")
    second._hub_version = 2
    third = _make_event("third")
    third._hub_version = 3

    # First handoff moves ownership to the successor (hub version 4).
    assert await asyncio.wait_for(runner._handle_message(second), 5) is None
    assert router.owner_for(session_key) == "successor-gen"

    # The successor finishes the turn; its normal cleanup releases ownership.
    assert router.unregister(session_key, "successor-gen", 4) is True
    # A later user turn re-owns the session and releases it again.
    assert await router.route(session_key, {
        "session_key": session_key, "event": {"text": "fourth"},
    }) == "successor-gen"
    assert router.unregister(
        session_key, "successor-gen",
        successor_received[-1][1]["_discord_hub_version"]) is True

    # Bounded: before the repair this handoff refuses on the deleted version
    # and retries forever against a ready successor.
    assert await asyncio.wait_for(runner._handle_message(third), 5) is None

    assert [record["event"]["text"] for _, record in successor_received] == [
        "second", "fourth", "third",
    ]
    assert len(handoffs) == 2  # no retry storm across the cleanup cycles
    handler.assert_not_called()
    assert not adapter._pending_messages
    assert not drain_queue_path().exists()
    assert len(predecessor_received) == 3  # handoffs never re-delivered to it


async def _record(sink, key, record):
    sink.append((key, record))


@pytest.mark.asyncio
async def test_dead_hub_refuses_honestly_after_attach_deadline():
    """Crash-only fallback: when the hub itself refuses every handoff (hub
    died, connection gone) and no successor ever attaches, the predecessor
    waits out the successor-attach deadline and then refuses honestly — a
    loud refusal, never a silent drop and never a durable snapshot."""
    adapter, handoffs = _hub_adapter(successor_ready=False)
    adapter.overlap_successor_attach_timeout = 0.02

    async def dead_hub(method, params=None):
        handoffs.append(params or {})
        raise ConnectionError("Discord hub is not attached")

    adapter._call = dead_hub
    adapter.set_message_handler(AsyncMock())
    handler = adapter._message_handler
    runner = _make_gate_runner(adapter)
    runner._draining = True
    runner._restart_requested = True
    runner._busy_input_mode = "queue"
    event = _make_event("hub is gone")

    result = await runner._handle_message(event)

    assert isinstance(result, str) and "not accepting new work" in result
    assert len(handoffs) >= 2  # retried past the first refusal before giving up
    handler.assert_not_called()
    session_key = runner._session_key_for_source(event.source)
    # Crash-only fallback keeps no durable copy (user contract, Nov 2026):
    # honest refusal, nothing snapshotted, nothing parked in-memory.
    assert not drain_queue_path().exists()
    assert not claimed_drain_queue_path().exists()
    assert session_key not in adapter._pending_messages


@pytest.mark.asyncio
async def test_busy_owned_session_followup_stays_with_predecessor_in_memory():
    """Owned in-flight work is what the drain waits out: a follow-up on a
    RUNNING session stays with the predecessor's in-memory FIFO — never the
    drain queue (the successor takes the session only after handover)."""
    adapter, handoffs = _hub_adapter(successor_ready=True)
    runner = _make_gate_runner(adapter)
    runner._draining = True
    runner._restart_requested = True
    runner._busy_input_mode = "queue"
    event = _make_event("owned follow-up")
    session_key = runner._session_key_for_source(event.source)
    runner._is_session_running = lambda key: key == session_key
    runner._running_agents[session_key] = MagicMock()

    result = await runner._handle_message(event)

    # Owned work: the drain gate is transparent and the busy path queues the
    # follow-up in-memory for the turn the predecessor is still finishing.
    assert result is None
    assert handoffs == []
    assert adapter._pending_messages.get(session_key) is event or (
        session_key in adapter._pending_messages
    )
    assert not drain_queue_path().exists()
