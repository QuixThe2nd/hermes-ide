"""A turn the user did not start says what started it, as the first row of its progress card.

Every scenario enters through the code that creates the turn in production and ends at the
messages a chat adapter received; only the model run and the chat platform are stand-ins.
The wording itself is pinned by the shared table (test_context_injection_labels.py).
"""
import asyncio
import json
import sys
import time
from types import SimpleNamespace

import pytest
import yaml

import gateway.run as gateway_run
from gateway.config import DeliveryTarget, GatewayConfig, Platform, PlatformConfig
from gateway.context_injection_labels import CONTEXT_INJECTION_RECALL_START_LABEL as RECALL
from gateway.platforms.base import BasePlatformAdapter, SendResult
from gateway.platforms.event import MessageEvent
from gateway.session import SessionSource, build_session_key
from gateway.session_context import clear_session_vars, set_session_vars
from tools import async_delegation as delegation
from tools.async_delegation_handover import record_detached_run
from tools.process_registry import process_registry
from tools.terminal_tool import _handle_terminal

PREFIX = "⏰ Started by: "
SOURCE = SessionSource(platform=Platform.DISCORD, chat_type="dm", chat_id="42", user_id="42")
KEY = build_session_key(SOURCE)
ROUTE = {"platform": "discord", "chat_type": "dm", "chat_id": "42", "user_id": "42", "session_key": KEY}


class Chat(BasePlatformAdapter):
    """Keeps the current text of every message, as the chat would show it."""

    def __init__(self, platform=Platform.DISCORD):
        super().__init__(PlatformConfig(enabled=True, token="x", typing_indicator=False), platform)
        self.shown = {}

    async def connect(self, **kwargs):
        return True

    async def disconnect(self):
        pass

    async def get_chat_info(self, chat_id):
        return {"id": chat_id}

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        self.shown[f"m{len(self.shown)}"] = content
        return SendResult(success=True, message_id=f"m{len(self.shown) - 1}")

    async def edit_message(self, chat_id, message_id, content, **kwargs):
        self.shown[message_id] = content
        return SendResult(success=True, message_id=message_id)

    def cards(self):
        """The rows of each turn's progress card, in order."""
        return [text.strip("`\n").split("\n") for text in self.shown.values()
                if "web_search" in text or PREFIX in text]


class PlainChat(Chat):
    edit_message = BasePlatformAdapter.edit_message


class CardChat(Chat):
    def native_task_cards_enabled(self):
        return True


class Model:
    """The model run: look memory up, call one tool, answer."""
    recall = True
    prompts: list = []
    during = None  # called once, inside the first run

    def __init__(self, **kwargs):
        self.tools, self.session_id = [], kwargs.get("session_id")

    def run_conversation(self, message, conversation_history=None, task_id=None, **kwargs):
        cls = type(self)
        cls.prompts.append(message)
        if cls.recall:
            self.status_callback("lifecycle", RECALL)
        if self.tool_progress_callback:
            self.tool_progress_callback("tool.started", "web_search", "query", {})
        during, cls.during = cls.during, None
        if during:
            during()
        time.sleep(0.3)
        return {"final_response": "done", "messages": [], "api_calls": 1}


class Gateway:
    def __init__(self, home, monkeypatch):
        self.home = home
        self.configure()
        monkeypatch.setitem(sys.modules, "run_agent", SimpleNamespace(AIAgent=Model))
        monkeypatch.setattr(gateway_run, "_hermes_home", home)
        monkeypatch.setenv("HERMES_HOME", str(home))
        monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs", lambda: {"api_key": "x"})
        monkeypatch.setattr("agent.model_metadata.get_model_context_length", lambda *a, **k: 100_000)
        monkeypatch.setenv("GATEWAY_ALLOW_ALL_USERS", "true")
        for name, value in (("recall", True), ("prompts", []), ("during", None)):
            monkeypatch.setattr(Model, name, value)
        self.runner = gateway_run.GatewayRunner(GatewayConfig())
        self.runner._running = True
        self.attach(Chat())

    def configure(self, **display):
        config = {"display": {"tool_progress": "all", "context_injection_content": False, **display}}
        (self.home / "config.yaml").write_text(yaml.dump(config), encoding="utf-8")

    def attach(self, chat):
        self.chat = chat
        self.runner.adapters = {chat.platform: chat}
        chat.set_message_handler(self.runner._handle_message)
        chat.set_busy_session_handler(self.runner._handle_active_session_busy_message)

    async def settle(self):
        while pending := [*self.chat._background_tasks, *self.runner._background_tasks]:
            await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), 30)
        return self.chat.cards()

    async def inject(self, evt):
        assert await self.runner._inject_watch_notification("the prompt for the model", evt) is True
        return await self.settle()

    async def say(self, text="hello"):
        await self.chat.handle_message(MessageEvent(text=text, source=SOURCE, message_id=text))
        return await self.settle()


@pytest.fixture
def gateway(tmp_path, monkeypatch):
    return Gateway(tmp_path, monkeypatch)


def finished(**fields):
    return {"type": "async_delegation", "status": "completed", "delegation_id": "deleg_1", **ROUTE, **fields}


def ended(**fields):
    return {"type": "completion", "session_id": "proc_1", "exit_code": 0, "command": "make", **ROUTE, **fields}


def opened_by(row):
    """The card of a turn started by *row*: that row on top, above the recall row."""
    return [PREFIX + row, RECALL]


# ── what started the turn ──


@pytest.mark.asyncio
@pytest.mark.parametrize("evt,row", [
    (finished(description="fix the login page", goal="long brief"), "background task finished: fix the login page"),
    (finished(status="error", description="d"), "background task failed: d"),
    (finished(goal="tidy up\nthen test"), "background task finished: tidy up"),
    (finished(), "background task finished"),
    (ended(description="build the app"), "background command finished: build the app"),
    (ended(exit_code=2), "background command failed (exit code 2)"),
    ({"type": "watch_match", "session_id": "proc_1", "command": "serve", **ROUTE, "description": "dev server"},
     "a background command printed something I was watching for: dev server"),
    ({"type": "solar_flare", **ROUTE}, "an automatic event, not a message"),
])
async def test_background_result_opens_its_card_with_the_reason(gateway, evt, row):
    (rows,) = await gateway.inject(evt)
    assert rows[:2] == opened_by(row)
    assert sum(PREFIX in line for line in rows) == 1
    assert Model.prompts == ["the prompt for the model"]


@pytest.mark.asyncio
async def test_a_hostile_description_stays_one_harmless_line(gateway):
    (rows,) = await gateway.inject(ended(description="use `x`\nkey sk-ant-api03-" + "Ab1" * 30))
    assert rows[0].startswith(PREFIX + "background command finished: use 'x' key ")
    assert "Ab1Ab1Ab1" not in rows[0]
    assert rows[1] == RECALL


@pytest.mark.asyncio
async def test_session_handed_over_from_the_command_line(gateway):
    gateway.runner.config = GatewayConfig(platforms={Platform.DISCORD: PlatformConfig(
        enabled=True, token="x", notification_channel=DeliveryTarget(Platform.DISCORD, "42", name="here"))})
    await gateway.runner._process_handoff({"id": "cli-session", "handoff_platform": "discord", "title": "t"})
    (rows,) = await gateway.settle()
    assert rows[:2] == opened_by("this session was moved here from the command line")


@pytest.mark.asyncio
async def test_a_real_command_is_described_from_its_launch_to_the_card(gateway):
    tokens = set_session_vars(platform="discord", chat_id="42", chat_type="dm", user_id="42", session_key=KEY)
    try:
        _handle_terminal({"command": "true", "background": True, "notify": True, "description": "count the files"})
    finally:
        clear_session_vars(tokens)
    await gateway.runner._run_process_watcher({**process_registry.pending_watchers.pop(), "check_interval": 0.1})
    (rows,) = await gateway.settle()
    assert rows[:2] == opened_by("background command finished: count the files")


@pytest.mark.asyncio
async def test_commands_that_finish_together_are_counted(gateway):
    await asyncio.gather(*(
        gateway.runner._enqueue_process_completion_notification(
            f"text {i}", ended(session_id=f"proc_{i}", exit_code=i, started_at=time.time(), description="d"))
        for i in range(3)))
    (rows,) = await gateway.settle()
    assert rows[:2] == opened_by("3 background commands finished (2 failed)")


@pytest.mark.asyncio
async def test_delegations_that_finish_together_are_counted(gateway):
    events = [finished(delegation_id=f"d{i}", description="d", dispatched_at=time.time(), summary="s") for i in range(2)]
    for evt in events:
        delegation._persist_dispatch(evt)
        delegation._persist_completion(evt, {"status": "completed"})
    assert await gateway.runner._deliver_async_delegation_group(events) is True
    (rows,) = await gateway.settle()
    assert rows[:2] == opened_by("2 background tasks finished")


@pytest.mark.asyncio
@pytest.mark.parametrize("words,detail", [
    ({"description": "fix the login page"}, "fix the login page"),
    ({}, "long brief"),  # written before descriptions were kept
])
@pytest.mark.parametrize("kind,output,ending", [
    ("", None, "ended, result unknown"),  # its work died with the gateway; the others ran on in a service
    (delegation.RESULT_KIND_LANE, {"type": "turn_end", "message": {"content": [{"text": "Built."}]}}, "finished"),
    (delegation.RESULT_KIND_CLI_AGENT, {"type": "result", "subtype": "success", "is_error": False, "result": "Built."},
     "finished"),
])
async def test_a_delegation_whose_gateway_died_keeps_its_description(
        gateway, monkeypatch, tmp_path, kind, output, ending, words, detail):
    monkeypatch.setattr(process_registry, "_is_gateway", True)
    delegation._persist_dispatch({"delegation_id": "d1", "goal": "long brief\nits details", "session_key": KEY,
                                  "dispatched_at": time.time(), "result_kind": kind, **words})
    if output:
        (tmp_path / "run.log").write_text(json.dumps(output))
        (tmp_path / "run.log.code").write_text("0")
        assert record_detached_run(
            "d1", unit="run.service", stdout=str(tmp_path / "run.log"), started_at=time.time(), timeout_seconds=0,
            prompt="long brief", model="m", goal_brief_path=None, workdir=str(tmp_path), session_dir=str(tmp_path),
            spec={"name": "dev", "harness": "omp", "models": ["m"]}, attempts=[], restores=0, mcp_path=None)
    with delegation._transaction() as conn:
        conn.execute("UPDATE async_delegations SET owner_pid=?, owner_started_at=?", (2**22 + 1, 1))
    delegation.recover_abandoned_delegations()
    delegation.restore_undelivered_completions(process_registry.completion_queue)
    await gateway.runner._settle_abandoned_delegations()
    evt = await asyncio.to_thread(process_registry.completion_queue.get, timeout=30)
    gateway.runner._enrich_async_delegation_routing(evt)
    assert await gateway.runner._deliver_async_delegation_group([evt]) is True
    (rows,) = await gateway.settle()
    assert rows[:2] == opened_by(f"background task {ending}: {detail}")


@pytest.mark.asyncio
async def test_goal_continuation(gateway, monkeypatch):
    from hermes_cli import goals
    decision = {"should_continue": True, "continuation_prompt": "keep going", "message": ""}
    monkeypatch.setattr(goals, "GoalManager", lambda **kw: SimpleNamespace(
        is_active=lambda: True, evaluate_after_turn=lambda *a, **k: decision, state=None))
    await gateway.runner._post_turn_goal_continuation(
        session_entry=SimpleNamespace(session_id="s"), source=SOURCE, final_response="partly")
    decision["should_continue"] = False
    await gateway.chat.handle_message(gateway.runner._session_state(KEY).conversation.queued_events.pop())
    (rows,) = await gateway.settle()
    assert rows[:2] == opened_by("continuing your goal")


@pytest.mark.asyncio
async def test_loop_wakeup(gateway):
    from hermes_cli.loops import LoopManager, save_loop
    entry = await gateway.runner.async_session_store.get_or_create_session(SOURCE)
    state = LoopManager(session_id=entry.session_id).set("check the build", interval_seconds=60, route=ROUTE)
    state.next_due_at = 1.0
    save_loop(entry.session_id, state)
    await gateway.runner._loop_wakeup_fire_one(entry.session_id, state, time.time(), set())
    (rows,) = await gateway.settle()
    assert rows[:2] == opened_by("scheduled /loop check")


@pytest.mark.asyncio
async def test_resume_after_a_restart(gateway):
    await gateway.runner.async_session_store.get_or_create_session(SOURCE)
    assert gateway.runner.session_store.mark_resume_pending(KEY, "restart_interrupted")
    assert gateway.runner._schedule_resume_pending_sessions() == 1
    (rows,) = await gateway.settle()
    assert rows[:2] == opened_by("picking up after a restart")


@pytest.mark.asyncio
async def test_plugin_injection(gateway):
    await gateway.runner.async_session_store.get_or_create_session(SOURCE)
    assert await gateway.runner._dispatch_plugin_message_injection(
        plugin_id="calendar", session_key=KEY, content="meeting in 5 minutes")
    (rows,) = await gateway.settle()
    assert rows[:2] == opened_by("plugin calendar")


# ── who does and does not get a row ──


def during_the_turn(gateway, start):
    """Run *start* on the gateway loop while the first turn's model is working."""
    loop = asyncio.get_running_loop()
    Model.during = lambda: asyncio.run_coroutine_threadsafe(start(), loop).result(10)


@pytest.mark.asyncio
async def test_event_queued_behind_a_user_turn_names_itself_on_its_own_card(gateway):
    during_the_turn(gateway, lambda: gateway.runner._inject_watch_notification("later", ended(description="build")))
    user, internal = await gateway.say()
    assert not any(PREFIX in line for line in user)
    assert internal[:2] == opened_by("background command finished: build")


@pytest.mark.asyncio
async def test_user_message_queued_behind_an_internal_turn_has_no_row(gateway):
    during_the_turn(gateway, lambda: gateway.chat.handle_message(
        MessageEvent(text="/queue and then?", source=SOURCE, message_id="u2")))
    internal, user = await gateway.inject(ended(description="build"))
    assert internal[:2] == opened_by("background command finished: build")
    assert not any(PREFIX in line for line in user)


@pytest.mark.asyncio
async def test_row_shows_without_recall(gateway):
    Model.recall = False
    (rows,) = await gateway.inject(ended())
    assert rows[0] == PREFIX + "background command finished" and "web_search" in rows[1]


async def _no_text_card(gateway, monkeypatch):
    gateway.configure(tool_progress="off")


async def _muted(gateway, monkeypatch):
    gateway.configure(suppress_warning_notifications=True)
    return {"type": "watch_disabled", "message": "m"}


async def _mission(gateway, monkeypatch):
    monkeypatch.setattr("plugins.missions.find_active_mission_for_chat", lambda chat: {"mission_id": "m"})


async def _cannot_edit(gateway, monkeypatch):
    gateway.attach(PlainChat())


async def _native_cards(gateway, monkeypatch):
    gateway.attach(CardChat(Platform.SLACK))
    return {"platform": "slack", "session_key": KEY.replace("discord", "slack")}


async def _broken_row(gateway, monkeypatch):
    monkeypatch.setattr("gateway.context_injection_labels.turn_trigger_row", lambda *a: 1 / 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", [_no_text_card, _muted, _mission, _cannot_edit, _native_cards, _broken_row])
async def test_no_row_but_the_turn_still_runs(gateway, monkeypatch, surface):
    fields = await surface(gateway, monkeypatch) or {}
    await gateway.inject(ended(**fields))
    assert Model.prompts == ["the prompt for the model"]
    assert not any(PREFIX in text for text in gateway.chat.shown.values())


@pytest.mark.asyncio
async def test_a_muted_diagnostic_turn_shows_nothing(gateway, monkeypatch):
    await gateway.inject(ended(**await _muted(gateway, monkeypatch)))
    assert Model.prompts == ["the prompt for the model"]
    assert gateway.chat.shown == {}


def test_trigger_survives_the_restart_queue():
    from gateway.run_drain_queue import deserialize_drain_event, serialize_drain_event
    event = MessageEvent(text="t", source=SOURCE, internal=True, turn_trigger={"kind": "loop"})
    record = json.loads(json.dumps(serialize_drain_event(KEY, event)))
    assert deserialize_drain_event(record)[1].turn_trigger == {"kind": "loop"}
