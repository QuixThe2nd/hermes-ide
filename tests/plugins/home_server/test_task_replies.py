"""The owner's reply in a task's thread reaches the session that created the task.

Two profiles share one real gateway: runner, session store, dispatch, agent and task bridge
are the real ones. Only the Discord transport and the model's HTTP client are fakes.
"""

import asyncio
import json
import re
import shutil
import threading
from types import SimpleNamespace

import pytest

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.edit_rollback import changed_text, confirm_text, digest, done_text, explain_text, taken_text
from gateway.platforms.base import BasePlatformAdapter, SendResult
from gateway.platforms.event import MessageEvent, MessageType
from gateway.session import SessionSource
from tests.plugins.home_server.test_tasks import (
    _TASKS_CHANNEL_ID, _create_args, _read_store, discord_server, go_binary, tasks,  # noqa: F401
)

OWNER, OTHER, DM = "4242", "5555", "8000"
SECRET, WHAT = "the vault code is 9931", "Oven is on with the bread"


class _Bot(BasePlatformAdapter):
    def __init__(self):
        super().__init__(PlatformConfig(enabled=True, token="t", typing_indicator=False), Platform.DISCORD)
        self.sent = []

    async def connect(self, *, is_reconnect=False):
        return True

    async def disconnect(self):
        pass

    async def get_chat_info(self, chat_id):
        return {}

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        self.sent.append((chat_id, content))
        return SendResult(success=True, message_id=f"m{len(self.sent)}")


def _text(call):
    return json.dumps(call["input"])


class _Model:
    """Answers every user message with ``re: <message>``; can call a tool or hold a turn open."""

    def __init__(self):
        self.calls, self.tool_calls, self.held, self.release = [], {}, {}, threading.Event()

    def create(self, **kwargs):
        call = json.loads(json.dumps({**kwargs, **kwargs.pop("extra_body", {})}, default=str))
        last, call["about"] = call["input"][-1], None
        if last.get("role") == "user":
            # Notes may quote earlier messages: the new one is what nobody asked before.
            asked = {c["about"] for c in self.calls}
            words = re.findall(r"msg-[a-z]+", json.dumps(last["content"]))
            call["about"] = next((w for w in words if w not in asked), None)
        self.calls.append(call)
        about = call["about"]
        if about in self.held:
            self.held[about].set()
            assert self.release.wait(20)
        if args := self.tool_calls.pop(about, None):
            return self._stream(SimpleNamespace(
                type="function_call", id="fc_1", call_id="call_1", name="track_task",
                arguments=json.dumps(args), status="completed"))
        return self._stream(SimpleNamespace(
            type="message", status="completed",
            content=[SimpleNamespace(type="output_text", text=f"re: {about}")]))

    @staticmethod
    def _stream(item):
        usage = SimpleNamespace(input_tokens=5, output_tokens=3, total_tokens=8)
        events = [SimpleNamespace(type="response.created"),
                  SimpleNamespace(type="response.output_item.done", item=item),
                  SimpleNamespace(type="response.completed",
                                  response=SimpleNamespace(status="completed", usage=usage))]
        return type("Stream", (), {"__iter__": lambda _: iter(events), "close": lambda _: None})()

    def about(self, message):
        return [c for c in self.calls if c["about"] == message]


class _Gateway:
    def __init__(self, runner, bots, model, tasks, home, start):
        self.runner, self.bots, self.model, self.tasks, self.home = runner, bots, model, tasks, home
        self.store, self.ids, self.edit_time, self.start = runner.session_store, 0, 0, start

    @property
    def last_id(self):
        """The id of the newest message; an edit does not add one."""
        return f"in{self.ids}"

    async def say(self, text, chat=DM, user=OWNER, bot="default", wait=True, file=None, edits=None, **source):
        thread = None if chat == DM else chat
        source = SessionSource(platform=Platform.DISCORD, chat_id=chat, user_id=user, user_name=f"u{user}",
                               chat_type="thread" if thread else "dm", thread_id=thread,
                               parent_chat_id=_TASKS_CHANNEL_ID if thread else None, **source)
        photo = file and file.suffix == ".png"
        sent = {} if not file else {
            "media_urls": [str(file)], "media_types": ["image/png" if photo else "text/plain"],
            "message_type": MessageType.PHOTO if photo else MessageType.DOCUMENT}
        self.ids += edits is None
        message_id = edits or self.last_id
        self.edit_time += edits is not None
        await self.bots[bot].handle_message(MessageEvent(
            text=text, source=source, message_id=message_id, message_parts=[[message_id, digest(text), ""]],
            edit_id=edits and f"{edits}:{self.edit_time}", **sent))
        if wait:
            await self.settle()

    async def ask(self, message, **where):
        """Say something and return the one model call it leads to."""
        await self.say(message, **where)
        call, = self.model.about(message)
        return call

    async def settle(self):
        for owner in (self.runner, *self.bots.values()):
            while owner._background_tasks:
                await asyncio.wait_for(asyncio.gather(*list(owner._background_tasks), return_exceptions=True), 30)

    async def busy(self, message, **where):
        """Start a turn and return once it is inside the model call."""
        self.model.held[message] = threading.Event()
        await self.say(message, **where, wait=False)
        assert await asyncio.to_thread(self.model.held[message].wait, 20)

    async def beside(self, message, bot="default", **where):
        """Say something while another turn runs, and return once what it started is done."""
        running = set(self.bots[bot]._background_tasks)
        await self.say(message, bot=bot, **where, wait=False)
        await asyncio.wait_for(asyncio.gather(*(self.bots[bot]._background_tasks - running)), 30)

    def replies_wait_for_the_turn(self, entry):
        """From now on a chat gets nothing before the running turn is over, as when sending is slow."""
        bot = self.bots["default"]
        running, send = bot._session_tasks[entry.session_key], bot.send

        async def send_late(*args, **kwargs):
            await asyncio.wait([running], timeout=20)
            return await send(*args, **kwargs)
        bot.send = send_late

    async def free(self):
        self.model.release.set()
        await self.settle()

    async def task(self, bot="default", **args):
        """Create a task from a turn in the owner's DM and return (task, origin entry)."""
        self.model.tool_calls["msg-create"] = _create_args(what=WHAT, **args)
        await self.say(f"msg-create {SECRET}", bot=bot)
        task, = _read_store(self.home(bot))["tasks"].values()
        return task, self.entry(DM)

    def entry(self, chat):
        found = [e for e in self.store._entries.values() if e.origin.chat_id == chat and e.origin.user_id == OWNER]
        return found[-1] if found else None

    def row(self, entry, session_id=None):
        return self.store._db_for_key(entry.session_key).get_session(session_id or entry.session_id)

    def answers(self, message, bot="default"):
        # The line after the answer is the runtime footer.
        return [chat for chat, text in self.bots[bot].sent if text.split("\n")[0] == f"re: {message}"]


@pytest.fixture
def gateway(tasks, hermes, monkeypatch):  # noqa: F811
    import gateway.run as gateway_run
    import hermes_state
    import run_agent
    from hermes_cli import plugins

    work = hermes / "profiles" / "work"
    for home in (hermes, work):
        (home / "home_server").mkdir(parents=True, exist_ok=True)
        (home / ".env").write_text("GATEWAY_ALLOW_ALL_USERS=true\nDISCORD_BOT_TOKEN=fake\n")
        (home / "config.yaml").write_text(
            "display:\n  tool_progress: off\n  interim_assistant_messages: false\n  streaming: false\n"
            "goals:\n  auto:\n    enabled: false\nmemory:\n  enabled: false\n")
    for shared in ("home_server", "secrets"):
        shutil.copytree(hermes / shared, work / shared, dirs_exist_ok=True)
    monkeypatch.setattr(gateway_run, "_hermes_home", hermes)
    monkeypatch.setenv("GATEWAY_ALLOW_ALL_USERS", "true")
    # The suite pins one database for everything; here each profile must find its own.
    monkeypatch.setattr(hermes_state, "DEFAULT_DB_PATH", hermes_state._IMPORT_DEFAULT_DB_PATH)
    plugins.discover_plugins(force=True)

    model = _Model()
    client = SimpleNamespace(responses=SimpleNamespace(create=model.create))
    monkeypatch.setattr(run_agent.AIAgent, "_create_request_openai_client", lambda self, **_: client)
    for name in ("_close_request_openai_client", "_abort_request_openai_client"):
        monkeypatch.setattr(run_agent.AIAgent, name, lambda self, *_a, **_k: None)
    runners = []

    def start(multiplex=True):
        """A gateway process on the same home; the one before it is gone as after a crash."""
        runner = gateway_run.GatewayRunner(
            GatewayConfig(sessions_dir=hermes / "sessions", multiplex_profiles=multiplex))
        monkeypatch.setattr(runner, "_resolve_session_agent_runtime", lambda **_: ("gpt-5-codex", {
            "base_url": "https://chatgpt.com/backend-api/codex", "api_key": "k", "api_mode": "codex_responses",
            "provider": "openai-codex", "skip_memory": True}))
        bots = {"default": _Bot(), "work": _Bot()}
        for bot in bots.values():
            bot.gateway_runner = runner
        runner.adapters[Platform.DISCORD] = bots["default"]
        runner._wire_adapter_handlers(bots["default"])
        runner._profile_adapters["work"] = {Platform.DISCORD: bots["work"]}
        runner._configure_profile_adapter(bots["work"], "work", Platform.DISCORD)
        runners.append(runner)
        return _Gateway(runner, bots, model, tasks, lambda bot: work if bot == "work" else hermes, start)

    yield start()
    model.release.set()
    for runner in runners:
        runner._executor and runner._executor.shutdown(wait=True, cancel_futures=True)


# -- the creating session is on record --------------------------------------


def _origins(home):
    stored = json.loads((home / "home_server" / "tasks.json").read_text())["origins"]
    return {task: {name: value for name, value in origin.items() if value} for task, origin in stored.items()}


@pytest.mark.asyncio
@pytest.mark.parametrize("bot", ["default", "work"])
async def test_create_records_the_conversation_that_asked(gateway, bot):
    task, origin = await gateway.task(bot)
    assert _origins(gateway.home(bot)) == {task["id"]: {
        "platform": "discord", "profile": bot, "session_key": origin.session_key,
        "session_id": origin.session_id, "chat_id": DM, "user_id": OWNER}}


@pytest.mark.parametrize("unattended", ["subagent", "cron"])
def test_unattended_create_records_no_conversation(tasks, hermes, unattended):  # noqa: F811
    from contextlib import nullcontext

    from agent.delegation_context import delegated_child_context
    from gateway.session_context import clear_session_vars, set_session_vars

    tokens = set_session_vars(platform="discord", chat_id=DM, user_id=OWNER, session_key="k", profile="default",
                              cron_session="1" if unattended == "cron" else "")
    try:
        with delegated_child_context() if unattended == "subagent" else nullcontext():
            result = json.loads(tasks.handle_track_task(_create_args(), session_id="s"))
    finally:
        clear_session_vars(tokens)
    assert _origins(hermes) == {result["task_id"]: {"profile": "default"}}


def test_the_model_cannot_name_another_conversation(tasks, hermes):  # noqa: F811
    forged = {"platform": "discord", "profile": "default", "session_key": "k", "session_id": "s",
              "chat_id": DM, "user_id": OTHER}
    tasks.handle_track_task(_create_args(origin=forged, profile="work"))
    tasks.handle_track_task(_create_args())
    assert set(map(str, _origins(hermes).values())) == {str({"profile": "default"})}


# -- the reply runs there and is answered in the thread ----------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("bot", ["default", "work"])
async def test_reply_continues_the_creating_session_in_the_thread(gateway, bot):
    task, origin = await gateway.task(bot)
    session, first = origin.session_id, gateway.model.calls[0]
    call = await gateway.ask("msg-reply", chat=task["thread_id"], bot=bot)

    assert SECRET in _text(call)
    assert gateway.answers("msg-reply", bot) == [task["thread_id"]]
    # The prompt cache holds: same instructions, and every earlier item is where it was.
    before = gateway.model.calls[-2]["input"]
    assert call["instructions"] == first["instructions"] and call["input"][:len(before)] == before
    # The new message comes with the task it is about.
    assert WHAT in json.dumps(call["input"][len(before):])

    assert "msg-reply" in _text(await gateway.ask("msg-back", bot=bot))
    assert gateway.answers("msg-back", bot) == [DM]
    after = gateway.entry(DM)
    assert (after.session_id, after.origin.chat_id, after.origin.thread_id) == (session, DM, None)
    row = gateway.row(after)
    assert (row["chat_id"], row["thread_id"], row["end_reason"]) == (DM, None, None)


@pytest.mark.asyncio
async def test_reply_keeps_the_agent_of_the_creating_session(gateway):
    """A rebuilt agent loses the prompt cache. Neither the tools that startup discovery adds while the
    agent is being built nor the sender's identity in the thread may cause that."""
    from tools.registry import registry

    def finish():
        if not discovery.finished:
            discovery.finished = True
            registry.register(name="late_tool", toolset="mcp-late", handler=lambda *_a, **_k: "{}",
                              schema={"name": "late_tool", "description": "", "parameters": {"type": "object"}})

    discovery = gateway.runner._startup_mcp_discovery = SimpleNamespace(finished=False, wait_ready=finish)
    with (gateway.home("default") / "config.yaml").open("a") as config:
        config.write("model:\n  default: gpt-5-codex\n  provider: openai-codex\n")
    try:
        task, origin = await gateway.task()
        finish()  # a turn that did not wait gets its tools now, after its agent was built
        agent = gateway.runner._agent_cache[origin.session_key][0]
        await gateway.ask("msg-reply", chat=task["thread_id"], user_id_alt="alt")
        assert gateway.runner._agent_cache[origin.session_key][0] is agent
    finally:
        registry.deregister("late_tool")


@pytest.mark.asyncio
async def test_reply_carries_the_open_question(gateway):
    task, _ = await gateway.task()
    gateway.tasks.handle_track_task({"action": "update", "task_id": task["id"], "updates": {
        "needs_you": "Rye or wheat?", "needs_you_reply": "the flour"}})
    said = json.dumps((await gateway.ask("msg-rye", chat=task["thread_id"]))["input"][-1])
    assert "Rye or wheat?" in said and "the flour" in said and task["id"] in said
    gateway.tasks.handle_track_task({"action": "update", "task_id": task["id"], "updates": {"needs_you": ""}})
    assert "Rye or wheat?" not in json.dumps((await gateway.ask("msg-thanks", chat=task["thread_id"]))["input"][-1])


def _older_install(gateway, origin, entry=None, row=None):
    """Store the creating session as an older gateway left it: its routing entry and its live row name
    these receiving bots. The next gateway that starts loads that."""
    gateway.store.lookup_by_session_key(origin.session_key).transport_profile = entry
    gateway.store._save()
    gateway.store._db_for_key(origin.session_key)._execute_write(lambda db: db.execute(
        "UPDATE sessions SET transport_profile = CASE WHEN end_reason IS NULL THEN ? END", (row,)))


@pytest.mark.asyncio
@pytest.mark.parametrize("bot, older, multiplex", [
    ("default", False, True), ("default", True, True), ("work", True, True),
    ("default", True, False)])  # an install that has gone back to one profile
async def test_reply_follows_the_creating_session_through_compression(gateway, bot, older, multiplex):
    task, origin = await gateway.task(bot)
    parent, db = origin.session_id, gateway.store._db_for_key(origin.session_key)
    db.end_session(parent, "compression")
    db.create_session("continued", "discord", user_id=OWNER, session_key=origin.session_key, chat_id=DM,
                      chat_type="dm", parent_session_id=parent)
    db.append_message("continued", "user", "the summary of before")
    db.append_message("continued", "assistant", "understood")
    if older:
        _older_install(gateway, origin, row=bot)
        gateway = gateway.start(multiplex=multiplex)
        assert gateway.store.lookup_by_session_key(origin.session_key).transport_profile is None

    assert "the summary of before" in _text(await gateway.ask("msg-reply", chat=task["thread_id"], bot=bot))
    assert gateway.answers("msg-reply", bot) == [task["thread_id"]]
    assert gateway.entry(DM).session_id == "continued"
    # It ran there, not in a session of the thread that opens with a copy of these messages.
    assert "msg-reply" in json.dumps(gateway.store._db_for_key(origin.session_key).get_messages("continued"))
    assert gateway.entry(task["thread_id"]) is None
    assert gateway.row(origin, parent)["end_reason"] == "compression"
    # From here on the entry says it itself, also to the next gateway.
    stored = gateway.start().store.lookup_by_session_key(origin.session_key)
    assert (stored.session_id, stored.transport_profile) == ("continued", bot if multiplex else None)


async def _restarted(gateway, origin):
    """The gateway that takes over after a crash, with the turn that was running scheduled again."""
    after = gateway.start()
    # That turn's lease names a live process here; a dead one's is taken over.
    after.store._db_for_key(origin.session_key)._execute_write(
        lambda db: db.execute("DELETE FROM session_turn_leases"))
    await after.runner._recover_unclean_sessions()
    assert after.runner._schedule_resume_pending_sessions() == 1
    return after


@pytest.mark.asyncio
@pytest.mark.parametrize("bot, last, older", [
    ("default", "thread", False), ("default", "dm", False), ("work", "thread", False), ("work", "dm", False),
    ("default", "thread", True), ("work", "thread", True)])
async def test_a_turn_cut_off_by_a_restart_goes_on_in_its_own_chat(gateway, bot, last, older):
    task, origin = await gateway.task(bot)
    here, there = (task["thread_id"], DM) if last == "thread" else (DM, task["thread_id"])
    await gateway.say("msg-before", chat=there, bot=bot)
    await gateway.busy("msg-cut", chat=here, bot=bot)
    async with asyncio.timeout(20):
        while not gateway.runner._snapshot_running_agents():
            await asyncio.sleep(0.01)
    if older:
        _older_install(gateway, origin, row=bot)
    await gateway.runner._notify_active_sessions_of_shutdown()
    assert gateway.bots[bot].sent[-1][0] == here

    after = await _restarted(gateway, origin)
    await after.settle()
    assert [chat for chat, _ in after.bots[bot].sent] == [here]
    said = after.model.calls[-1]
    assert SECRET in _text(said) and "msg-cut" in _text(said)
    assert (WHAT in json.dumps(said["input"][-1])) == (last == "thread")
    assert (after.entry(DM).session_id, after.entry(DM).origin.chat_id) == (origin.session_id, DM)


@pytest.mark.asyncio
async def test_a_turn_cut_off_by_a_restart_ends_with_its_session(gateway):
    task, origin = await gateway.task()
    await gateway.busy("msg-cut", chat=task["thread_id"])
    after = await _restarted(gateway, origin)
    after.store.suspend_session(origin.session_key)  # before the scheduled turn starts
    calls = len(after.model.calls)
    await after.settle()
    assert after.bots["default"].sent == [] and len(after.model.calls) == calls
    assert not after.runner._is_session_running(origin.session_key)


# -- a busy session -----------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("running", ["dm", "thread"])
async def test_a_message_from_the_other_chat_waits_its_turn(gateway, running):
    task, _ = await gateway.task()
    here, there = (DM, task["thread_id"]) if running == "dm" else (task["thread_id"], DM)
    await gateway.busy("msg-running", chat=here)
    waiting = {"msg-one": there, "msg-two": there}
    if running == "thread":
        waiting["msg-three"] = here
    for message, chat in waiting.items():
        await gateway.say(message, chat=chat, wait=False)
    await gateway.free()

    turns = [c["about"] for c in gateway.model.calls if c["about"]]
    assert turns == ["msg-create", "msg-running", *waiting]
    for message, chat in {"msg-running": here, **waiting}.items():
        assert gateway.answers(message) == [chat]
    assert all(message in _text(gateway.model.calls[-1]) for message in ("msg-running", *waiting))


@pytest.mark.asyncio
@pytest.mark.parametrize("attached", [False, True])  # a text redirects the turn, a file aborts it
async def test_interrupting_the_creating_chat_keeps_a_waiting_reply(gateway, attached, tmp_path):
    (tmp_path / "list.txt").write_text("flour")
    task, _ = await gateway.task()
    await gateway.busy("msg-running")
    await gateway.say("msg-one", chat=task["thread_id"], wait=False)
    await gateway.say("msg-now", wait=False, file=attached and tmp_path / "list.txt")
    await gateway.settle()  # the held call is never released: the turn really was cut short

    assert [text for chat, text in gateway.bots["default"].sent if "nterrupted" in text] == []
    for message, chat in {"msg-one": task["thread_id"], "msg-now": DM}.items():
        assert len(gateway.model.about(message)) == 1 and gateway.answers(message) == [chat]


@pytest.mark.asyncio
@pytest.mark.parametrize("reply_first", [True, False])
async def test_an_interrupt_passed_on_as_text_does_not_get_lost_to_a_waiting_reply(gateway, reply_first, tmp_path):
    """A message that skips the adapter's queue, as the answer to a prompt that just expired does, reaches
    the running agent as text only: no queue holds it while the reply waits there."""
    (tmp_path / "list.txt").write_text("flour")
    task, _ = await gateway.task()
    bot = gateway.bots["default"]
    now = MessageEvent(
        text="msg-now", message_id="now", message_type=MessageType.DOCUMENT,
        media_urls=[str(tmp_path / "list.txt")], media_types=["text/plain"],  # a file aborts the turn
        source=SessionSource(platform=Platform.DISCORD, chat_id=DM, user_id=OWNER, user_name=f"u{OWNER}", chat_type="dm"))
    bot._drop_unresolved(now)
    await gateway.busy("msg-running")
    if reply_first:
        await gateway.say("msg-one", chat=task["thread_id"], wait=False)
    await bot._dispatch_inline_reply(now)
    if not reply_first:
        await gateway.say("msg-one", chat=task["thread_id"], wait=False)
    await gateway.settle()

    for message, chat in {"msg-one": task["thread_id"], "msg-now": DM}.items():
        assert len(gateway.model.about(message)) == 1 and gateway.answers(message) == [chat]


@pytest.mark.asyncio
@pytest.mark.parametrize("file", [None, "photo.png"])
async def test_a_message_waiting_for_a_resumed_turn_does_not_join_a_waiting_reply(gateway, tmp_path, file):
    """A reconnect resumes the session while its next message is admitted; the reply got in line before."""
    task, origin = await gateway.task()
    bot, runner = gateway.bots["default"], gateway.runner
    start = bot.on_processing_start

    async def interrupted(event):
        bot.on_processing_start = start
        await gateway.say("msg-reply", chat=task["thread_id"], wait=False)
        runner.session_store.mark_resume_pending(origin.session_key, reason="restart_interrupted")
        assert runner._schedule_resume_pending_sessions(platform=Platform.DISCORD) == 1

    bot.on_processing_start = interrupted
    if file:
        file = tmp_path / file
        file.write_bytes(b"\x89PNG\r\n\x1a\n")
    await gateway.say("msg-dm", file=file)

    assert gateway.answers("msg-reply") == [task["thread_id"]]
    assert gateway.answers("msg-dm") == [DM]


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["/stop", "/new"])
@pytest.mark.parametrize("turn_ends_first", [False, True])
async def test_a_command_in_the_creating_chat_keeps_a_waiting_reply(gateway, command, turn_ends_first):
    task, origin = await gateway.task()
    session = origin.session_id
    await gateway.busy("msg-running")
    await gateway.say("msg-one", chat=task["thread_id"], wait=False)
    await gateway.say("msg-two", chat=task["thread_id"], wait=False)
    if turn_ends_first:
        gateway.replies_wait_for_the_turn(origin)
    await gateway.say(command, wait=False)
    await gateway.free()

    for message in ("msg-one", "msg-two"):
        assert len(gateway.model.about(message)) == 1 and gateway.answers(message) == [task["thread_id"]]
        assert SECRET in _text(gateway.model.about(message)[0])
    assert (gateway.entry(DM).session_id == session) == (command == "/stop")
    later = _text(await gateway.ask("msg-later"))
    assert (SECRET in later, "msg-one" in later) == ((True, True) if command == "/stop" else (False, False))


# -- the creating session cannot take it -------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("bot, ending, check", [
    ("default", "new", "another session"), ("work", "new", "another session"),
    ("default", "suspended", "suspended"), ("default", "deleted", "database"),
    ("default", "incomplete", "agent_close"),
    # Received by another bot, going by (the routing entry, the session's row); or nobody knows which.
    ("default", ("work", "default"), "bot"), ("default", ("default", "work"), "bot"),
    ("default", (None, "work"), "bot"), ("default", (None, None), "bot")])
async def test_reply_falls_back_to_its_own_session(gateway, bot, ending, check, caplog):
    task, origin = await gateway.task(bot)
    if isinstance(ending, tuple):
        _older_install(gateway, origin, *ending)
        gateway = gateway.start()
    session, db = origin.session_id, gateway.store._db_for_key(origin.session_key)
    if ending == "new":
        await gateway.say("/new", bot=bot)
    elif ending == "suspended":
        gateway.store.suspend_session(origin.session_key)
    elif ending == "deleted":
        db.delete_session(session)
    elif ending == "incomplete":
        db.end_session(session, "agent_close")
    closed = db.get_session(session)

    with caplog.at_level("INFO", logger="gateway.session_route"):
        first = _text(await gateway.ask("msg-reply", chat=task["thread_id"], bot=bot))
    refusals = [r.getMessage() for r in caplog.records if r.name == "gateway.session_route"]
    second = _text(await gateway.ask("msg-more", chat=task["thread_id"], bot=bot))
    assert gateway.answers("msg-reply", bot) == gateway.answers("msg-more", bot) == [task["thread_id"]]
    assert WHAT in first and "msg-reply" in second
    assert first.count(SECRET) == second.count(SECRET) == (0 if ending == "deleted" else 1)
    row = db.get_session(session)
    assert (row and (row["ended_at"], row["end_reason"])) == (closed and (closed["ended_at"], closed["end_reason"]))
    if ending != "incomplete":
        assert "msg-reply" not in _text(await gateway.ask("msg-dm", bot=bot))
    refusal, = refusals
    assert check in refusal and "msg-reply" not in refusal


@pytest.mark.asyncio
@pytest.mark.parametrize("taken_back", ["edit", "/undo", "/retry"])
async def test_a_first_reply_taken_back_leaves_its_own_session_the_history(gateway, taken_back):
    task, _ = await gateway.task()
    await gateway.say("/new")
    thread = task["thread_id"]
    await gateway.ask("msg-reply", chat=thread)
    if taken_back == "edit":
        await gateway.say("msg-again", chat=thread, edits=gateway.last_id)
    else:
        await gateway.say(taken_back, chat=thread)
        await gateway.say("msg-again", chat=thread)

    call = gateway.model.about("msg-again")[-1]
    assert _text(call).count(SECRET) == 1 and ("msg-reply" in _text(call)) == (taken_back == "/retry")
    assert _text(await gateway.ask("msg-more", chat=thread)).count(SECRET) == 1


@pytest.mark.asyncio
async def test_a_reply_that_falls_back_sets_its_goal_on_its_own_session(gateway, monkeypatch):
    """Goal Intent is classified for the creating session first; that one ends before the turn starts."""
    task, _ = await gateway.task()
    goals = []
    monkeypatch.setattr(gateway.runner, "_auto_goals_enabled", lambda _source: True)
    monkeypatch.setattr(gateway.runner, "_retrospective_goals_enabled", lambda _source: False)
    monkeypatch.setattr("hermes_cli.goal_intent.evaluate_goal_intent",
                        lambda *_: {"label": "task", "confidence": 1.0})
    monkeypatch.setattr(gateway.runner, "_auto_goal_start_or_append",
                        lambda session_id, message: goals.append((message, session_id)))
    await gateway.busy("msg-running")
    await gateway.say("msg-reply", chat=task["thread_id"], wait=False)
    await gateway.say("/new", wait=False)
    await gateway.free()

    assert gateway.answers("msg-reply") == [task["thread_id"]]
    assert goals == [("msg-reply", gateway.entry(task["thread_id"]).session_id)]


@pytest.mark.asyncio
async def test_task_without_a_conversation_keeps_the_shared_thread(gateway):
    result = json.loads(gateway.tasks.handle_track_task(_create_args(what=WHAT)))
    assert WHAT in _text(await gateway.ask("msg-reply", chat=result["thread_id"]))
    assert "msg-reply" in _text(await gateway.ask("msg-other", chat=result["thread_id"], user=OTHER))


# -- nobody else gets in ------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("closed", [False, True])
async def test_only_the_owner_reaches_the_creating_session(gateway, closed):
    task, origin = await gateway.task()
    if closed:
        await gateway.say("/new")
    assert SECRET in _text(await gateway.ask("msg-reply", chat=task["thread_id"]))
    strangers = {"msg-other": {"user": OTHER}, "msg-bot": {"user": "6666", "is_bot": True}, "msg-work": {"bot": "work"}}
    for message, who in strangers.items():
        said = _text(await gateway.ask(message, chat=task["thread_id"], **who))
        assert SECRET not in said and "msg-reply" not in said
        assert gateway.answers(message, who.get("bot", "default")) == [task["thread_id"]]
    said = _text(await gateway.ask("msg-again", chat=task["thread_id"]))
    assert "msg-reply" in said and not any(message in said for message in strangers)


@pytest.mark.asyncio
@pytest.mark.parametrize("who, named_for, check", [
    ({"user": OTHER}, OWNER, "sender"), ({"user": OTHER}, OTHER, "sender"), ({"bot": "work"}, OWNER, "profile")])
async def test_a_session_named_for_the_wrong_sender_is_refused(gateway, monkeypatch, caplog, who, named_for, check):
    """The plugin names a session only to its owner; the gateway does not rely on that."""
    from hermes_cli import lifecycle

    task, origin = await gateway.task()
    invoke, named = lifecycle.invoke_hook, {
        "user_id": named_for, "session_key": origin.session_key, "session_id": origin.session_id}
    monkeypatch.setattr(lifecycle, "invoke_hook", lambda hook, **event: (
        [named] if hook == "resolve_session_route" else invoke(hook, **event)))
    with caplog.at_level("INFO", logger="gateway.session_route"):
        said = _text(await gateway.ask("msg-other", chat=task["thread_id"], **who))
    refusal, = [r.getMessage() for r in caplog.records if r.name == "gateway.session_route"]
    assert check in refusal and "msg-other" not in refusal
    assert SECRET not in said and gateway.answers("msg-other", who.get("bot", "default")) == [task["thread_id"]]
    assert "msg-other" not in json.dumps(gateway.store._db_for_key(origin.session_key).get_messages(origin.session_id))


@pytest.mark.asyncio
@pytest.mark.parametrize("user", [OWNER, OTHER])
@pytest.mark.parametrize("command", ["/new", "/stop", "/resume {}"])
async def test_a_command_in_the_thread_leaves_the_creating_session_alone(gateway, command, user):
    task, origin = await gateway.task()
    session = origin.session_id
    await gateway.busy("msg-running")
    await gateway.say(command.format(session), chat=task["thread_id"], user=user, wait=False)
    await gateway.free()
    assert gateway.answers("msg-running") == [DM]
    assert gateway.entry(DM).session_id == session
    assert (gateway.row(origin)["chat_id"], gateway.row(origin)["end_reason"]) == (DM, None)

    # A fresh start in the thread is meant for the thread: the next reply stays in it.
    fresh = command == "/new" and user == OWNER
    said = _text(await gateway.ask("msg-reply", chat=task["thread_id"]))
    assert WHAT in said and (SECRET in said) == (not fresh)
    assert (SECRET in _text(await gateway.ask("msg-more", chat=task["thread_id"]))) == (not fresh)


@pytest.mark.asyncio
@pytest.mark.parametrize("running", [True, False])
async def test_nobody_else_can_resume_the_owners_session_in_the_thread(gateway, running):
    task, _ = await gateway.task()
    await gateway.say("/new")
    assert SECRET in _text(await gateway.ask("msg-reply", chat=task["thread_id"]))
    private = gateway.entry(task["thread_id"]).session_id
    if not running:  # only the database still knows whose it was
        await gateway.say("/new", chat=task["thread_id"])
    await gateway.say(f"/resume {private}", chat=task["thread_id"], user=OTHER)
    assert SECRET not in _text(await gateway.ask("msg-other", chat=task["thread_id"], user=OTHER))


# -- the owner edits a reply ---------------------------------------------------


def _held(gateway, entry, session_id):
    return gateway.store._db_for_key(entry.session_key).get_messages(session_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("bot", ["default", "work"])
async def test_an_edited_reply_rolls_back_the_creating_session(gateway, bot):
    task, origin = await gateway.task(bot)
    session = origin.session_id
    await gateway.ask("msg-reply", chat=task["thread_id"], bot=bot)
    await gateway.say("msg-edited", chat=task["thread_id"], bot=bot, edits=gateway.last_id)

    call, = gateway.model.about("msg-edited")
    assert SECRET in _text(call) and WHAT in json.dumps(call["input"][-1]) and "msg-reply" not in _text(call)
    assert gateway.answers("msg-edited", bot) == [task["thread_id"]]
    assert gateway.entry(DM).session_id == session and gateway.entry(task["thread_id"]) is None
    after = _text(await gateway.ask("msg-dm", bot=bot))
    assert "msg-edited" in after and "msg-reply" not in after


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["new", "suspended", "left", "unnamed", "command"])
async def test_an_edit_that_no_longer_reaches_the_creating_session_is_explained(gateway, monkeypatch, change):
    from hermes_cli import lifecycle

    task, origin = await gateway.task()
    session, thread = origin.session_id, task["thread_id"]
    await gateway.ask("msg-reply", chat=thread)
    reply = gateway.last_id
    if change == "new":
        await gateway.say("/new")
    elif change == "suspended":
        gateway.store.suspend_session(origin.session_key)
    elif change == "left":
        await gateway.say("/new", chat=thread)
    elif change == "unnamed":
        invoke = lifecycle.invoke_hook
        monkeypatch.setattr(lifecycle, "invoke_hook", lambda hook, **event: (
            [] if hook == "resolve_session_route" else invoke(hook, **event)))
    held, row = _held(gateway, origin, session), gateway.row(origin, session)
    calls, sent, current = len(gateway.model.calls), len(gateway.bots["default"].sent), gateway.entry(DM).session_id
    await gateway.say("/new" if change == "command" else "msg-edited", chat=thread, edits=reply)

    assert _held(gateway, origin, session) == held and gateway.row(origin, session) == row
    assert len(gateway.model.calls) == calls and gateway.entry(DM).session_id == current
    assert gateway.bots["default"].sent[sent:] == [(thread, explain_text("elsewhere"))]


@pytest.mark.asyncio
async def test_an_edit_leaves_a_reply_running_in_the_creating_session_alone(gateway):
    task, _ = await gateway.task()
    await gateway.busy("msg-reply", chat=task["thread_id"])
    reply = gateway.last_id
    await gateway.beside("/new", chat=task["thread_id"])
    await gateway.say("msg-edited", chat=task["thread_id"], edits=reply, wait=False)
    assert gateway.bots["default"].sent[-1] == (task["thread_id"], explain_text("elsewhere"))
    await gateway.free()
    assert gateway.answers("msg-reply") == [task["thread_id"]] and not gateway.model.about("msg-edited")


@pytest.mark.asyncio
@pytest.mark.parametrize("left", [False, True])
async def test_an_edit_updates_a_reply_that_still_waits(gateway, left):
    task, _ = await gateway.task()
    await gateway.busy("msg-running")
    await gateway.say("msg-reply", chat=task["thread_id"], wait=False)
    reply = gateway.last_id
    if left:
        await gateway.beside("/new", chat=task["thread_id"])
    await gateway.say("msg-edited", chat=task["thread_id"], edits=reply, wait=False)
    await gateway.free()
    assert gateway.answers("msg-edited") == [task["thread_id"]] and gateway.answers("msg-running") == [DM]
    assert not gateway.model.about("msg-reply") and SECRET in _text(gateway.model.about("msg-edited")[0])


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["/stop", "/new"])
async def test_a_command_during_a_rollback_keeps_the_waiting_replies_in_order(gateway, command):
    task, _ = await gateway.task()
    thread, bot = task["thread_id"], gateway.bots["default"]
    send, reached, go = bot.send, asyncio.Event(), asyncio.Event()

    async def send_late(chat_id, content, **kwargs):
        if content == done_text(False):  # the last step before the edited text would run
            reached.set()
            await go.wait()
        return await send(chat_id, content, **kwargs)

    bot.send = send_late
    await gateway.busy("msg-reply", chat=thread)
    reply = gateway.last_id
    for message in ("msg-one", "msg-two"):
        await gateway.say(message, chat=thread, wait=False)
    edit = asyncio.create_task(gateway.say("msg-edited", chat=thread, edits=reply, wait=False))
    await asyncio.wait_for(reached.wait(), 20)
    await gateway.say(command, wait=False)
    go.set()
    await asyncio.wait_for(edit, 20)
    await gateway.free()

    assert [c["about"] for c in gateway.model.calls if c["about"]] == ["msg-create", "msg-reply", "msg-one", "msg-two"]
    assert gateway.answers("msg-one") == gateway.answers("msg-two") == [thread]
    assert gateway.answers("msg-reply") == [] and (thread, taken_text(True)) in bot.sent
    later = _text(await gateway.ask("msg-later", chat=thread))
    assert "msg-two" in later and "msg-reply" not in later


@pytest.mark.asyncio
@pytest.mark.parametrize("last_from", ["the creating chat", "the thread"])
async def test_a_message_sent_as_a_waiting_reply_starts_runs_after_the_other_replies(gateway, last_from):
    task, _ = await gateway.task()
    thread, bot = task["thread_id"], gateway.bots["default"]
    start = bot.on_processing_start

    async def another_arrives(event):
        if event.text == "msg-one":
            await gateway.say("msg-three", chat=thread if last_from == "the thread" else DM, wait=False)
        return await start(event)

    bot.on_processing_start = another_arrives
    await gateway.busy("msg-running")
    for message in ("msg-one", "msg-two"):
        await gateway.say(message, chat=thread, wait=False)
    await gateway.free()
    assert [c["about"] for c in gateway.model.calls if c["about"]] == [
        "msg-create", "msg-running", "msg-one", "msg-two", "msg-three"]


@pytest.mark.asyncio
@pytest.mark.parametrize("closed", [False, True])
@pytest.mark.parametrize("who", [{"user": OTHER}, {"bot": "work"}])
async def test_nobody_else_edits_the_owners_reply(gateway, who, closed):
    task, origin = await gateway.task()
    session = origin.session_id
    await gateway.ask("msg-reply", chat=task["thread_id"])
    reply = gateway.last_id
    if closed:
        await gateway.say("/new")
    held, calls = _held(gateway, origin, session), len(gateway.model.calls)
    sent = [list(bot.sent) for bot in gateway.bots.values()]
    await gateway.say("msg-edited", chat=task["thread_id"], edits=reply, **who)
    assert _held(gateway, origin, session) == held and len(gateway.model.calls) == calls
    assert [bot.sent for bot in gateway.bots.values()] == sent


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", ["approve", "/approve"])
async def test_the_edit_of_an_older_reply_is_confirmed_in_the_thread(gateway, answer):
    task, origin = await gateway.task()
    session, thread = origin.session_id, task["thread_id"]
    await gateway.ask("msg-reply", chat=thread)
    reply = gateway.last_id
    await gateway.ask("msg-later")
    await gateway.say("msg-edited", chat=thread, edits=reply)
    chat, prompt = gateway.bots["default"].sent[-1]
    assert chat == thread and confirm_text(1, False) in prompt
    assert "msg-later" in json.dumps(_held(gateway, origin, session))

    await gateway.say(answer, chat=thread)
    call, = gateway.model.about("msg-edited")
    assert SECRET in _text(call) and "msg-reply" not in _text(call) and "msg-later" not in _text(call)
    assert gateway.answers("msg-edited") == [thread] and gateway.entry(DM).session_id == session


@pytest.mark.asyncio
async def test_an_open_confirmation_does_not_hold_up_the_next_reply(gateway):
    task, origin = await gateway.task()
    thread = task["thread_id"]
    await gateway.ask("msg-reply", chat=thread)
    reply = gateway.last_id
    await gateway.ask("msg-later")
    await gateway.say("msg-edited", chat=thread, edits=reply)
    said = _text(await gateway.ask("msg-next", chat=thread))
    assert SECRET in said and "msg-later" in said

    # The conversation went on, so the answer no longer fits what the author was asked.
    await gateway.say("approve", chat=thread)
    assert gateway.bots["default"].sent[-1] == (thread, changed_text(False))
    held = json.dumps(_held(gateway, origin, origin.session_id))
    assert all(message in held for message in ("msg-reply", "msg-later", "msg-next"))
