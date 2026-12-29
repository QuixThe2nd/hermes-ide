"""Automatic goals through the real post-turn hook and the real Go binary.

Jev is a loopback server the binary reaches through HTTP_PROXY, so each test
states only the three probabilities and checks what the gateway does with them.
"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from agent.context_compressor import _INFLIGHT_TASK_REPLAY_HEADER
from agent.learn_prompt import build_learn_prompt
from agent.plan_prompt import build_plan_prompt
from cron.blueprint_catalog import CATALOG
from cron.scheduler_delivery import _cron_mirror_message
from gateway import jev_friction
from gateway.config import Platform
from gateway.jev_notice import go_formatter_binary
from gateway.run_message_edit import message_metadata
from hermes_cli import goals
from hermes_cli.blueprint_cmd import build_blueprint_seed
from hermes_cli.goals import GoalManager
from hermes_cli.init_command import build_init_prompt
from hermes_cli.loops import LoopManager
from tests.gateway.test_goal_auto import SESSION_KEY, SID, _decision, _event, _source, hermes_home, runner  # noqa: F401
from tools import async_delegation, process_registry
from tools.process_registry_notifications import format_process_notification

pytestmark = pytest.mark.skipif(go_formatter_binary() is None, reason="needs the Go toolchain or a cached binary")

UNFINISHED = {"finished": 0.1, "wait_user": 0.1, "wait_bg": 0.1}
FINISHED = {**UNFINISHED, "finished": 0.9}
WAIT_USER = {**UNFINISHED, "wait_user": 0.9}
WAIT_BG = {**UNFINISHED, "wait_bg": 0.9}
JOB_DONE = "[IMPORTANT: Background process 7 completed (exit code 0).\nOutput:\nok]"


@pytest.fixture
def jev(monkeypatch):
    """Answers with ``.answers`` (or the raw ``.body``) and keeps every request."""
    fake = SimpleNamespace(answers=UNFINISHED, status=200, body=None, requests=[])

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            fake.requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            body = fake.body or json.dumps(
                {"answers": {name: {"type": "noul", "noul": value} for name, value in fake.answers.items()}})
            self.send_response(fake.status)
            self.end_headers()
            self.wfile.write(body.encode())

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setenv("LITELLM_API_KEY", "test-key")
    for name in ("NO_PROXY", "no_proxy", "http_proxy"):
        monkeypatch.delenv(name, raising=False)
    yield fake
    server.shutdown()
    server.server_close()


@pytest.fixture
def judge():
    """The LLM judge, which would keep every goal going."""
    with patch.object(goals, "judge_goal", return_value=("continue", "not proven", False, None, False)) as fake:
        yield fake


@pytest.fixture
def chat(runner, jev, judge, monkeypatch):  # noqa: F811
    """One Discord conversation: ``turn`` stores a user row, then runs the hook."""
    db = goals._get_session_db()
    db.create_session(SID, "discord")
    adapter = SimpleNamespace(_pending_messages={})
    entry = SimpleNamespace(session_id=SID, origin=SimpleNamespace(user_id="user-1"))
    notices = AsyncMock()
    runner._async_session_store = SimpleNamespace(
        _store=runner.session_store, get_or_create_session=AsyncMock(return_value=entry))
    monkeypatch.setattr(runner, "_adapter_for_source", lambda _source: adapter)
    monkeypatch.setattr(runner, "_defer_goal_status_notice_after_delivery", notices)

    async def turn(text, reply="I looked at it.", *, label=None, kind=None, metadata=None, session_id=SID):
        """Returns the forced turn's prompt, or None when the goal does not continue."""
        entry.session_id = session_id
        db.append_message(session_id, "user", text, display_kind=kind, display_metadata=metadata)
        db.append_message(session_id, "assistant", reply)
        if label is not None:
            decision = {**_decision(label, text), "session_id": session_id}
            runner._take_pending_auto_goal_decision = AsyncMock(return_value=decision)
        else:
            runner._take_pending_auto_goal_decision = AsyncMock(return_value=None)
        await runner._run_post_turn_hooks(
            agent_result={"final_response": reply}, source=_source(), is_internal=kind is not None)
        queued = adapter._pending_messages.get(SESSION_KEY)
        if queued is not None and queued.internal:
            return adapter._pending_messages.pop(SESSION_KEY).text
        return None

    async def job_turn(text=JOB_DONE, **kwargs):
        return await turn(text, kind="internal_notification", **kwargs)

    return SimpleNamespace(turn=turn, job_turn=job_turn, db=db, adapter=adapter, notices=notices, jev=jev, judge=judge)


def _state(session_id=SID):
    return GoalManager(session_id=session_id).state


def _sent_messages(chat):
    return chat.jev.requests[-1]["state"]["recent_user_messages_oldest_first"]


@pytest.mark.asyncio
async def test_finished_reply_ends_the_goal_with_one_request(chat):
    chat.jev.answers = FINISHED
    with patch.object(goals, "draft_contract") as draft:
        assert await chat.turn("fix the proxy", "The proxy is fixed.", label="task") is None

    assert _state().status == "done"
    assert [call.args[1] for call in chat.notices.await_args_list] == ["✓ Goal achieved"]
    [request] = chat.jev.requests
    assert set(request["questions"]) == {"finished", "wait_user", "wait_bg"}
    assert request["state"] == {
        "recent_user_messages_oldest_first": ["fix the proxy"], "assistant_final_reply": "The proxy is fixed."}
    draft.assert_not_called()
    chat.judge.assert_not_called()


@pytest.mark.asyncio
async def test_waiting_on_the_user_pauses_until_an_approval(chat):
    chat.jev.answers = WAIT_USER
    assert await chat.turn("deploy it", "Deploy to production?", label="task") is None
    assert _state().status == "paused"

    chat.jev.answers = UNFINISHED
    assert "deploy it" in await chat.turn("go ahead", label="approval")
    assert _state().status == "active"


@pytest.mark.asyncio
async def test_background_work_waits_for_the_jobs_own_turn(chat):
    chat.jev.answers = WAIT_BG
    assert await chat.turn("run the build", "The build is running.", label="task") is None
    mgr = GoalManager(session_id=SID)
    assert mgr.is_active() and not mgr.is_waiting()  # nothing polls or wakes it

    chat.jev.answers = FINISHED
    assert await chat.job_turn(reply="The build passed.") is None
    assert _state().status == "done"
    assert _sent_messages(chat) == ["run the build"]


@pytest.mark.asyncio
async def test_unfinished_reply_gets_exactly_one_forced_turn(chat):
    prompt = await chat.turn("fix the proxy", label="task")
    assert "fix the proxy" in prompt and _state().status == "active"

    assert await chat.job_turn(prompt) is None
    assert _state().status == "paused"
    assert _state().paused_reason and chat.notices.await_count == 1  # only the first "continuing" line
    assert await chat.job_turn() is None
    chat.judge.assert_not_called()


@pytest.mark.asyncio
async def test_due_loop_wakes_the_chat_only_while_the_goal_waits_for_background_work(chat, runner, monkeypatch):  # noqa: F811
    bot = SimpleNamespace(handle_message=AsyncMock())
    monkeypatch.setattr(runner, "_adapters_for_profile", lambda _profile: {Platform.DISCORD: bot})
    LoopManager(SID).set("check the deploy", interval_seconds=300, route={
        "platform": "discord", "chat_id": "chat-1", "chat_type": "dm", "user_id": "user-1"})

    async def scan():
        await runner._loop_wakeup_fire_one(SID, LoopManager(SID).state, time.time(), set())

    assert await chat.turn("run the build", label="task")
    await scan()
    bot.handle_message.assert_not_awaited()  # the forced turn owns the chat

    chat.jev.answers = WAIT_BG
    assert await chat.job_turn(reply="The build is running.") is None
    waiting = chat.db.get_meta(f"goal:{SID}")
    await scan()
    [wakeup] = [call.args[0] for call in bot.handle_message.await_args_list]
    assert "check the deploy" in wakeup.text and wakeup.source.chat_id == "chat-1"
    assert chat.db.get_meta(f"goal:{SID}") == waiting  # asking changed nothing, so nothing wakes the goal


@pytest.mark.asyncio
@pytest.mark.parametrize("job_running", [True, False])
async def test_loop_reply_is_checked_only_once_no_job_is_left_to_report(chat, monkeypatch, job_running):
    job = process_registry.ProcessSession(
        id="proc_build", command="make", owner_task_id=SID, notify_on_complete=True, exited=not job_running)
    registry = process_registry.ProcessRegistry()
    registry._running[job.id] = job
    monkeypatch.setattr(process_registry, "process_registry", registry)
    chat.jev.answers = WAIT_BG
    await chat.turn("run the build", "The build is running.", label="task")
    GoalManager(session_id=SID).add_gate("exit 1")
    LoopManager(SID).set("check the deploy", interval_seconds=300)
    asked, waiting = len(chat.jev.requests), chat.db.get_meta(f"goal:{SID}")

    chat.jev.answers = UNFINISHED
    forced = await chat.turn(LoopManager(SID).fire_tick(), "The deploy is healthy.", kind="internal_notification")
    assert not LoopManager(SID).state.awaiting_response
    if job_running:
        # The build's own result still starts a turn, and the forced turn is kept for that one.
        assert (forced, len(chat.jev.requests), chat.db.get_meta(f"goal:{SID}")) == (None, asked, waiting)
        forced = await chat.job_turn()
    assert forced and _state().forced_turns == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("label", ["task", "approval", "chase"])
async def test_each_human_request_allows_one_more_forced_turn(chat, label):
    assert await chat.turn("fix the proxy", label="task")
    chat.jev.answers = WAIT_BG
    assert await chat.job_turn() is None  # still active, allowance spent

    chat.jev.answers = UNFINISHED
    assert await chat.turn("also restart it", label=label)
    assert await chat.job_turn() is None

    assert await chat.turn("still broken", label="chase")  # reopens the paused goal
    assert await chat.job_turn() is None


@pytest.mark.asyncio
async def test_chat_message_does_not_allow_another_forced_turn(chat):
    assert await chat.turn("fix the proxy", label="task")
    assert await chat.turn("nice weather", label="chat") is None


@pytest.mark.asyncio
async def test_spent_allowance_survives_reload_and_compaction(chat):
    assert await chat.turn("fix the proxy", label="task")
    assert goals.load_goal(SID).forced_turns == 1

    chat.db.end_session(SID, "compression")
    chat.db.create_session("child", "discord", parent_session_id=SID)
    assert goals.migrate_goal_to_session(SID, "child")
    [kept] = [row for row in chat.db.get_messages(SID) if row["role"] == "user"]
    chat.db.append_message("child", "user", kept["content"], timestamp=kept["timestamp"])  # the preserved tail
    assert await chat.job_turn(session_id="child") is None
    assert _state("child").status == "paused"
    assert _sent_messages(chat) == ["fix the proxy"]  # read back across the compaction


@pytest.mark.asyncio
@pytest.mark.parametrize("failure,error", [
    ({"status": 503}, "http_503"),
    ({"body": "<html>"}, "invalid_json"),
    ({"answers": {"finished": 0.1, "wait_user": 0.1}}, "schema_mismatch"),
    ({"answers": {**UNFINISHED, "finished": 1.5}}, "schema_mismatch"),
])
async def test_jev_failure_never_continues_and_stays_reopenable(chat, failure, error):
    vars(chat.jev).update(failure)
    assert await chat.turn("fix the proxy", label="task") is None
    assert _state().status == "paused" and error in _state().paused_reason
    chat.notices.assert_not_awaited()
    chat.judge.assert_not_called()

    vars(chat.jev).update(status=200, body=None, answers=UNFINISHED)
    assert await chat.turn("still broken", label="chase")


@pytest.mark.asyncio
@pytest.mark.parametrize("run,error", [
    (Mock(side_effect=TimeoutError), "bridge_error"),
    (Mock(return_value=SimpleNamespace(returncode=2, stdout="")), "bridge_exit"),
    (Mock(return_value=SimpleNamespace(returncode=0, stdout="[]")), "invalid_bridge_result"),
    (Mock(return_value=SimpleNamespace(returncode=0, stdout='{"decision": "retry"}')), "invalid_bridge_result"),
])
async def test_bridge_failure_never_continues(chat, run, error):
    with patch("gateway.jev_friction.subprocess.run", run):
        assert await chat.turn("fix the proxy", label="task") is None
    assert _state().status == "paused" and error in _state().paused_reason
    chat.judge.assert_not_called()


@pytest.mark.asyncio
async def test_only_messages_the_human_typed_are_sent(chat):
    from agent.context_compressor import SUMMARY_PREFIX

    bot = _event("deploy finished")
    bot.source.is_bot = True
    chat.db.append_message(SID, "user", "[Tue 2026-04-28 13:40:53 CEST] [operator] too old")
    for text, kind, metadata in [
        (JOB_DONE, "internal_notification", None),
        (f"[operator] {JOB_DONE}", None, None),
        ("[ASYNC DELEGATION COMPLETE — d1]\nAll done", "async_delegation_complete", None),
        ("[Continuing toward your standing goal]\nGoal: x", None, None),
        ("[System note: The previous turn was interrupted by a gateway restart.]", None, None),
        (f"{SUMMARY_PREFIX}\nThe user asked for a proxy fix.", None, None),
        ("[helper] deploy finished", None, message_metadata(bot)),
        ('[Tue 2026-04-28 13:41:53 CEST] [operator] [IMPORTANT: The user has invoked the "notes" skill, '
         'indicating they want you to follow its instructions. The full skill content is loaded below.]\n\n'
         'Read every note.\n\nThe user has provided the following instruction alongside the skill '
         'invocation: find the cert', None, None),
    ]:
        chat.db.append_message(SID, "user", text, display_kind=kind, display_metadata=metadata)
    chat.db.append_message(SID, "user", [
        {"type": "text", "text": "[operator] second"}, {"type": "image_url", "image_url": {"url": "data:,"}}])

    await chat.turn("[Tue 2026-04-28 13:42:53 CEST] [operator] third", label="task")
    assert _sent_messages(chat) == ["/notes find the cert", "second", "third"]


@pytest.mark.asyncio
@pytest.mark.parametrize("fields", [
    *({"result_kind": value} for name, value in vars(async_delegation).items() if name.startswith("RESULT_KIND_")),
    {},
    {"results": [{"task_index": 0, "status": "completed", "summary": "All done"}]},
    {"results": [{"task_index": 0, "status": "error", "error": "boom"}], "task_failure_notice": True},
], ids=lambda fields: fields.get("result_kind") or "-".join(fields) or "no kind")
async def test_no_delegation_report_is_sent_as_typed(chat, fields):
    """Renders every result kind for real, so one with a new heading fails here until Go knows it."""
    report = format_process_notification({
        "type": "async_delegation", "delegation_id": "d1", "goal": "fix the cert", "summary": "All done", **fields})
    for envelope in ("", "[operator] ", "[Triggering message id: `1`]\n\n[Tue 2026-04-28 13:40:53 CEST] [operator] "):
        chat.db.append_message(SID, "user", envelope + report)

    await chat.turn("[operator] fix the proxy", label="task")
    assert _sent_messages(chat) == ["fix the proxy"]


@pytest.mark.asyncio
@pytest.mark.parametrize("row,typed", [
    pytest.param(_cron_mirror_message({"name": "nightly"}, "all good"), [], id="cron mirror"),
    pytest.param(f"{_INFLIGHT_TASK_REPLAY_HEADER}\n[operator] fix the proxy", ["fix the proxy"], id="restated"),
    pytest.param(build_plan_prompt("move the proxy"), ["/plan move the proxy"], id="plan"),
    pytest.param(build_learn_prompt("the deploy steps"), ["/learn the deploy steps"], id="learn"),
    pytest.param(build_learn_prompt(""), ["/learn"], id="learn without a request"),
    pytest.param(build_init_prompt("/srv/app", extra="keep it short"), ["/init keep it short"], id="init"),
    pytest.param(build_blueprint_seed(CATALOG[0]), [f"/blueprint {CATALOG[0].key}"], id="blueprint"),
])
async def test_only_the_typed_part_of_a_generated_row_is_sent(chat, row, typed):
    chat.db.append_message(SID, "user", row)
    await chat.turn("[operator] and now?", label="task")
    assert _sent_messages(chat) == [*typed, "and now?"]


@pytest.mark.asyncio
async def test_typed_contract_reaches_the_forced_turn(chat):
    prompt = await chat.turn(
        "fix the cert\noutcome: served by nginx\ndone when: cert valid AND reloaded\nverify: curl -v succeeds", label="task")
    for typed in ("fix the cert", "served by nginx", "cert valid AND reloaded", "curl -v succeeds"):
        assert typed in prompt


@pytest.mark.asyncio
async def test_explicit_goal_keeps_the_judge_and_its_budget(chat):
    GoalManager(session_id=SID).set("ship the release", max_turns=3)
    assert [bool(await chat.turn("go on")) for _ in range(3)] == [True, True, False]
    assert chat.judge.call_count == 3 and chat.jev.requests == []
    assert "turn budget exhausted" in _state().paused_reason


@pytest.mark.asyncio
@pytest.mark.parametrize("source,uses_judge", [("discord", False), ("cli", True), (None, False)])
async def test_goals_stored_without_an_origin(chat, source, uses_judge):
    if source:
        chat.db.create_session("old", source)
    stored = json.loads(goals.GoalState(goal="fix the proxy", created_at=time.time()).to_json())
    del stored["origin"], stored["forced_turns"]
    chat.db.set_meta("goal:old", json.dumps(stored))

    state = goals.load_goal("old")
    assert state.is_automatic is not uses_judge
    assert GoalManager(session_id="old").evaluate_after_turn("I looked.")["should_continue"]
    assert (chat.judge.call_count, len(chat.jev.requests)) == ((1, 0) if uses_judge else (0, 1))


@pytest.mark.asyncio
async def test_queued_human_message_is_checked_on_its_own_turn(chat):
    chat.adapter._pending_messages[SESSION_KEY] = _event("and the second one")
    assert await chat.turn("fix the proxy", label="task") is None
    assert chat.jev.requests == [] and _state().status == "active" and _state().forced_turns == 0


def _notice():
    event = _event(JOB_DONE)
    event.internal = True
    return event


def _queue_behind_notice(runner, adapter, event):  # noqa: F811
    """An internal notice holds the adapter's slot, so ``event`` waits in the overflow queue."""
    runner._enqueue_fifo(SESSION_KEY, _notice(), adapter)
    runner._fill_queue_slot(SESSION_KEY, adapter)
    runner._enqueue_fifo(SESSION_KEY, event, adapter)
    assert adapter._pending_messages[SESSION_KEY].internal and runner._overflow_queue(SESSION_KEY) == [event]


@pytest.mark.asyncio
@pytest.mark.parametrize("connected", [True, False])
async def test_human_message_behind_an_internal_notice_is_checked_on_its_own_turn(
    chat, runner, monkeypatch, connected,  # noqa: F811
):
    typed = _event("and the second one")
    _queue_behind_notice(runner, chat.adapter, typed)
    if not connected:
        monkeypatch.setattr(runner, "_adapter_for_source", lambda _source: None)

    await chat.turn("fix the proxy", label="task")
    assert chat.jev.requests == [] and _state().status == "active" and _state().forced_turns == 0
    assert runner._overflow_queue(SESSION_KEY) == [typed]
    assert runner._human_message_queued(_source())  # the hook swallows errors, so a raise would pass the above


@pytest.mark.asyncio
async def test_internal_events_alone_do_not_defer_the_check(chat, runner):  # noqa: F811
    notice = _notice()
    _queue_behind_notice(runner, chat.adapter, notice)

    await chat.turn("fix the proxy", label="task")
    assert len(chat.jev.requests) == 1 and _state().forced_turns == 1
    first, forced = runner._overflow_queue(SESSION_KEY)
    assert first is notice and runner._is_goal_continuation_event(forced)


@pytest.mark.asyncio
async def test_queued_human_message_does_not_defer_an_explicit_goal(chat, runner):  # noqa: F811
    GoalManager(session_id=SID).set("ship the release", max_turns=3)
    _queue_behind_notice(runner, chat.adapter, _event("and the second one"))

    await chat.turn("how is it going?")
    chat.judge.assert_called_once()


def test_nothing_is_queued_without_a_source_or_session_key(chat, runner, monkeypatch):  # noqa: F811
    _queue_behind_notice(runner, chat.adapter, _event("and the second one"))
    assert not runner._human_message_queued(None)
    monkeypatch.setattr(runner, "_session_key_for_source", lambda _source: "")
    assert not runner._human_message_queued(_source())


@pytest.mark.asyncio
async def test_failing_gate_spends_the_same_allowance(chat):
    chat.jev.answers = WAIT_BG
    await chat.turn("fix the proxy", label="task")
    GoalManager(session_id=SID).add_gate("echo broken; exit 1")
    chat.jev.answers = FINISHED
    asked = len(chat.jev.requests)

    assert "broken" in await chat.job_turn()
    assert await chat.job_turn() is None
    assert _state().status == "paused" and len(chat.jev.requests) == asked  # never reported as done


def _change_during_check(monkeypatch, change):
    """Applies *change* to the user's own copy of the goal while the check is out."""
    run = jev_friction._run_bridge

    def bridge(request, **kwargs):
        assert request["op"] == "evaluate_goal_delivery"
        change(GoalManager(session_id=SID))
        bridge.saved = goals.load_goal(SID)
        return run(request, **kwargs)

    monkeypatch.setattr(jev_friction, "_run_bridge", bridge)
    return bridge


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    lambda user: user.clear(), lambda user: user.pause(), lambda user: user.wait_for_seconds(600),
    lambda user: user.set("write the docs"),
], ids=["clear", "pause", "park", "replace"])
@pytest.mark.parametrize("answers, gate", [(UNFINISHED, None), (FINISHED, None), (FINISHED, "exit 1")],
                         ids=["unfinished", "finished", "gate failed"])
async def test_goal_the_user_changed_during_the_check_stays_as_they_left_it(chat, monkeypatch, change, answers, gate):
    chat.jev.answers = WAIT_BG
    await chat.turn("fix the proxy", label="task")
    if gate:
        GoalManager(session_id=SID).add_gate(gate)
    chat.jev.answers = answers
    check = _change_during_check(monkeypatch, change)

    assert await chat.job_turn() is None
    assert goals.load_goal(SID) == check.saved and check.saved.forced_turns == 0
    chat.notices.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("gates", [[], ["exit 1"]], ids=["checked", "gate failed"])
async def test_criteria_added_during_the_check_are_kept(chat, monkeypatch, gates):
    chat.jev.answers = WAIT_BG
    await chat.turn("fix the proxy", label="task")
    for command in gates:
        GoalManager(session_id=SID).add_gate(command)
    chat.jev.answers = UNFINISHED

    def add_criteria(user):
        user.add_subgoal("update the docs")
        user.add_gate("make lint")

    _change_during_check(monkeypatch, add_criteria)
    assert await chat.job_turn()
    stored = _state()
    assert stored.subgoals == ["update the docs"] and [gate.command for gate in stored.gates] == [*gates, "make lint"]
    assert stored.forced_turns == 1
