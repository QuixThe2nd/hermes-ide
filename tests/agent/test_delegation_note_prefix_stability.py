"""Reporting on live background jobs must never change bytes the model was already sent.

A provider caches a conversation up to the end of the last message. The job status used to be
added to the last message of each outgoing request only, so the next request sent that message
without it and the cached prefix stopped growing. These tests drive whole turns and compare the
requests that actually leave the agent.
"""

import copy
import json
import re
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agent.replay_cleanup import is_interrupted_tool_result
from hermes_constants import hermes_home_key
from hermes_state import SessionDB
from run_agent import AIAgent
from tools import async_delegation, delegation_runtime_note

SESSION = "conversation"
MOA_GUIDANCE = "[Mixture of Agents reference context]"
RAW_RESULT = "plain tool output, long enough to be wrapped as untrusted data"


@pytest.fixture(autouse=True)
def _quiet_turns(monkeypatch):
    monkeypatch.setattr("agent.title_generator.maybe_auto_title", lambda *a, **k: None)
    monkeypatch.setattr("hermes_cli.plugins.get_pre_turn_end_continue_message", lambda *a, **k: None)


class Jobs:
    """Live records in the real registry, on a clock that only moves when told to."""

    def __init__(self):
        self.now = 1_800_000_000.0
        self.calls = 0

    def add(self, job_id="deleg_1", **fields):
        async_delegation._records[job_id] = {
            "delegation_id": job_id, "goal": "g", "tool": "delegate_agent",
            "result_kind": async_delegation.RESULT_KIND_SUBAGENT, "status": "running", "_started": True,
            "parent_session_id": SESSION, "owner_home_key": hermes_home_key(), "dispatched_at": self.now,
            "progress_fn": lambda: (((self.calls, f"tool_{self.calls}", self.now),), True), **fields,
        }

    def set(self, status, job_id="deleg_1"):
        async_delegation._records[job_id]["status"] = status

    def tick(self):
        """Time passes and the workers do things: nothing here is a state change."""
        self.now += 37
        self.calls += 3


@pytest.fixture
def jobs(monkeypatch):
    live = Jobs()
    monkeypatch.setattr(delegation_runtime_note, "time", SimpleNamespace(
        time=lambda: live.now, strftime=time.strftime, localtime=time.localtime))
    async_delegation._reset_for_tests()
    yield live
    async_delegation._reset_for_tests()


@pytest.fixture
def db(tmp_path):
    database = SessionDB(db_path=tmp_path / "state.db")
    database.create_session(session_id=SESSION, source="cli", model="test/model")
    yield database
    database.close()


class RetryableError(Exception):
    status_code = 500


def _response(content="done", tool_calls=None):
    message = SimpleNamespace(content=content, tool_calls=tool_calls)
    choice = SimpleNamespace(message=message, finish_reason="tool_calls" if tool_calls else "stop")
    return SimpleNamespace(choices=[choice], model="test/model", usage=None)


def _tool_call(name, call_id):
    return SimpleNamespace(id=call_id, type="function", function=SimpleNamespace(name=name, arguments="{}"))


def _make_agent(db, *, tool="web_search", **kwargs):
    definition = {"type": "function", "function": {
        "name": tool, "description": "d", "parameters": {"type": "object", "properties": {}}}}
    options = {"api_key": "k", "base_url": "https://openrouter.ai/api/v1", "model": "anthropic/claude-opus-4.8", **kwargs}
    with (
        patch("model_tools.get_tool_definitions", return_value=[definition]),
        patch("model_tools.check_toolset_requirements", return_value={}),
        patch("agent.process_bootstrap.OpenAI"),
        patch("agent.model_metadata.fetch_model_metadata", return_value={}),
    ):
        agent = AIAgent(quiet_mode=True, skip_context_files=True, skip_memory=True,
                        session_id=SESSION, session_db=db, **options)
    if agent.provider != "moa":
        agent.client = MagicMock()
    agent._cached_system_prompt = "You are helpful."
    agent.compression_enabled = agent.save_trajectories = False
    return agent


def _run_turn(agent, jobs, prompt, steps, *, history=None, tool="web_search", output=None, errors=()):
    """Run one turn that makes ``len(steps)`` tool rounds and return ``(requests, result)``.

    Each step is ``None`` or a callable that changes a job while that round's tool runs. A request
    number in ``errors`` fails once before it is answered."""
    requests, calls, failed = [], iter(range(1000)), set()

    def answer(**api_kwargs):
        requests.append(copy.deepcopy(api_kwargs["messages"]))
        jobs.tick()
        done = len(requests) - len(failed)
        if done in errors and done not in failed:
            failed.add(done)
            raise RetryableError("server error")
        if done > len(steps) or not api_kwargs.get("tools"):
            return _response()
        return _response("", [_tool_call(tool, f"{prompt}-{next(calls)}")])

    def run_tool(*_args, **_kwargs):
        change = steps[len(requests) - len(failed) - 1]
        if change:
            change()
        return output or RAW_RESULT

    def call_llm(**kwargs):
        return answer(**kwargs) if kwargs["task"] == "moa_aggregator" else _response("advice")

    agent._interruptible_api_call = (
        agent._interruptible_api_call if agent.provider == "moa" else lambda api_kwargs: answer(**api_kwargs))
    with patch("model_tools.handle_function_call", side_effect=run_tool), patch("agent.moa_loop.call_llm", call_llm):
        return requests, agent.run_conversation(prompt, conversation_history=history)


def _bytes_sent(message):
    """A message without cache markers, nor the one-part list that exists only to carry one."""
    message = {key: value for key, value in message.items() if key != "cache_control"}
    content = message.get("content")
    if isinstance(content, list) and any("cache_control" in part for part in content):
        message["content"] = "".join(part["text"] for part in content)
    return json.dumps(message)


def _assert_append_only(requests):
    sent = [[_bytes_sent(message) for message in request] for request in requests]
    assert len(sent) > 1
    for earlier, later in zip(sent, sent[1:]):
        assert later[: len(earlier)] == earlier


def _text(message):
    content = message.get("content")
    return content if isinstance(content, str) else "".join(part.get("text", "") for part in content or [])


def _reports(messages):
    """``(job, state)`` pairs each tool result tells the model, one list per tool result."""
    return [re.findall(r"^- (\S+): (\w+)", _text(m), re.M) for m in messages if m["role"] == "tool"]


def _reload(db):
    """The conversation as a restarted gateway hands it to a new agent."""
    from gateway.run import _build_gateway_agent_history

    return _build_gateway_agent_history(db.get_messages_as_conversation(SESSION))[0]


@pytest.mark.parametrize("cache_markers", [False, True], ids=["automatic", "explicit_markers"])
def test_tool_steps_only_append_while_a_job_runs(jobs, db, cache_markers):
    jobs.add()
    agent = _make_agent(db)
    agent._use_prompt_caching = cache_markers

    requests, _ = _run_turn(agent, jobs, "go", [None] * 5)

    assert len(requests) == 6
    _assert_append_only(requests)
    assert _reports(requests[-1]) == [[("deleg_1", "running")], [], [], [], []]
    told, *unchanged = [_text(m) for m in requests[-1] if m["role"] == "tool"]
    # Harness text: outside the block that marks tool output as untrusted, and never a user message.
    assert told.index("deleg_1") > told.index("</untrusted_tool_result>")
    assert all(text.endswith("</untrusted_tool_result>") for text in unchanged)
    assert not any("deleg_1" in _text(m) for m in requests[-1] if m["role"] == "user")


def test_each_lifecycle_change_is_reported_once(jobs, db):
    jobs.add(_started=False)  # queued: the dispatch receipt already said so

    requests, _ = _run_turn(_make_agent(db), jobs, "go", [
        None, lambda: async_delegation._records["deleg_1"].update(_started=True), None,
        lambda: jobs.set("stalling"), None, lambda: jobs.set("finalizing"),
        lambda: jobs.set("completed"),  # the completion message carries the outcome
    ])

    _assert_append_only(requests)
    assert _reports(requests[-1]) == [
        [], [("deleg_1", "running")], [], [("deleg_1", "stalling")], [], [("deleg_1", "finishing")], []]


def test_parallel_tool_results_report_a_change_once(jobs, db):
    jobs.add()
    agent = _make_agent(db)
    batch = SimpleNamespace(content="", tool_calls=[_tool_call("web_search", f"c{n}") for n in range(3)])
    messages = []

    with patch("model_tools.handle_function_call", return_value=RAW_RESULT):
        agent._execute_tool_calls_concurrent(batch, messages, "task")

    assert sorted(_reports(messages)) == [[], [], [("deleg_1", "running")]]


def test_new_agent_on_a_reloaded_session_keeps_the_sent_prefix(jobs, db):
    jobs.add()
    before, _ = _run_turn(_make_agent(db), jobs, "first", [None, None])

    after, _ = _run_turn(
        _make_agent(db), jobs, "second", [None, lambda: jobs.set("stalling"), None], history=_reload(db))

    _assert_append_only(before + after)
    assert _reports(after[-1]) == [[("deleg_1", "running")], [], [], [("deleg_1", "stalling")], []]


def test_retry_resends_the_same_bytes(jobs, db):
    jobs.add()

    requests, result = _run_turn(_make_agent(db), jobs, "go", [None, None], errors={1, 2})

    assert result["final_response"] == "done"
    assert len(requests) == 5  # three answers, two of them after a failure
    _assert_append_only(requests)


def test_provider_fallback_sends_the_same_conversation(jobs, db):
    jobs.add()
    agent = _make_agent(db, fallback_model=[{"provider": "openai", "model": "gpt-4o"}])
    agent._api_max_retries = 1
    client = MagicMock(base_url="https://openrouter.ai/api/v1", api_key="fb-key")

    with patch("agent.auxiliary_client.resolve_provider_client", return_value=(client, "gpt-4o")):
        requests, _ = _run_turn(agent, jobs, "go", [None, None], errors={2})

    assert agent.model == "gpt-4o"
    assert len(requests) == 4
    # The system prompt names the serving model, so only the conversation is comparable.
    _assert_append_only([[m for m in request if m["role"] != "system"] for request in requests])


def test_moa_aggregator_requests_only_append(jobs, db, tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text(json.dumps({"moa": {"default_preset": "review", "presets": {"review": {
        "reference_models": [{"provider": "openai-codex", "model": "gpt-5.5"}],
        "aggregator": {"provider": "openrouter", "model": "anthropic/claude-opus-4.8"}}}}}), encoding="utf-8")
    jobs.add()
    agent = _make_agent(db, provider="moa", model="review", base_url="http://127.0.0.1/v1")

    requests, _ = _run_turn(agent, jobs, "go", [None, lambda: jobs.set("stalling"), None])

    # The advisor block is a separate message that is re-sent at the tail of every request.
    assert all(MOA_GUIDANCE in _text(request[-1]) for request in requests)
    conversation = [request[:-1] for request in requests]
    _assert_append_only(conversation)
    assert _reports(conversation[-1]) == [[("deleg_1", "running")], [("deleg_1", "stalling")], []]


def test_iteration_limit_summary_extends_the_sent_prefix(jobs, db):
    jobs.add()
    agent = _make_agent(db, max_iterations=2)
    agent._disable_streaming = True

    requests, _ = _run_turn(agent, jobs, "go", [None, None])
    summary = agent.client.chat.completions.create.call_args.kwargs["messages"]

    _assert_append_only([*requests, summary])
    # Strict providers reject any key that is not part of the chat schema.
    assert not any(key.startswith("display_") for message in summary for key in message)


@pytest.mark.parametrize("foreign", [
    None,
    {"parent_session_id": "another-conversation"},
    {"owner_home_key": "/another/home"},
    {"owner_home_key": ""},
    {"status": "completed"},
], ids=["no_job", "other_session", "other_home", "unknown_home", "finished"])
def test_without_an_owned_live_job_requests_are_untouched(jobs, db, foreign):
    if foreign:
        jobs.add(**foreign)

    with_registry, result = _run_turn(_make_agent(db, tool="terminal"), jobs, "go", [None, None], tool="terminal")

    _assert_append_only(with_registry)
    assert [_text(m) for m in with_registry[-1] if m["role"] == "tool"] == [RAW_RESULT] * 2
    assert not any("display_metadata" in m for m in result["messages"])


def test_job_dispatched_before_compaction_rotated_the_session_is_still_owned(jobs, db):
    db.end_session(SESSION, "compression")
    db.create_session(session_id="tip", source="cli", model="test/model", parent_session_id=SESSION)
    jobs.add()
    agent = _make_agent(db)
    agent.session_id = "tip"

    requests, _ = _run_turn(agent, jobs, "go", [None])

    assert _reports(requests[-1]) == [[("deleg_1", "running")]]


def test_many_jobs_are_spread_over_bounded_notes(jobs, db):
    for number in range(8):
        jobs.add(f"deleg_{number}", dispatched_at=jobs.now + number)

    requests, _ = _run_turn(_make_agent(db, tool="terminal"), jobs, "go", [None] * 3, tool="terminal")

    _assert_append_only(requests)
    rows = [_text(m) for m in requests[-1] if m["role"] == "tool"]
    assert [len(report) for report in _reports(requests[-1])] == [6, 2, 0]
    assert len({job for report in _reports(requests[-1]) for job, _state in report}) == 8
    assert "2 more" in rows[0] and "more" not in rows[1]
    assert all(len(row) - len(RAW_RESULT) <= 2100 for row in rows)


@pytest.mark.parametrize("tool,output,readable", [
    ("image_generate", '{"success": true, "image": "/x/a.png"}', lambda text: json.loads(text)["success"]),
    ("terminal", '{"output": "x\\n[Command interrupted]", "exit_code": 130}', is_interrupted_tool_result),
], ids=["media_result", "interrupt_marker"])
def test_results_the_harness_parses_are_left_alone(jobs, db, tool, output, readable):
    jobs.add()
    first, _ = _run_turn(_make_agent(db, tool=tool), jobs, "one", [None], tool=tool, output=output)
    parsed = [_text(m) for m in first[-1] if m["role"] == "tool"]
    assert parsed == [output] and readable(parsed[0])

    # The state was not dropped: the next ordinary result carries it.
    second, _ = _run_turn(_make_agent(db), jobs, "two", [None], history=_reload(db))
    assert [("deleg_1", "running")] in _reports(second[-1])


def test_state_is_told_again_only_when_the_model_can_no_longer_see_it(jobs, db):
    jobs.add()
    _run_turn(_make_agent(db), jobs, "first", [None])
    history = _reload(db)
    note = next(_text(m) for m in history if m["role"] == "tool").partition("</untrusted_tool_result>\n\n")[2]
    for message in history:
        if message["role"] == "tool":
            message["content"] = "[old tool output cleared]"

    # The tool output quotes a real note, which must not pass for the harness having said it.
    requests, _ = _run_turn(_make_agent(db, tool="terminal"), jobs, "second", [None, None],
                            history=history, tool="terminal", output=note)

    _, first, second = [_text(m) for m in requests[-1] if m["role"] == "tool"]
    assert first.startswith(note) and first.count("- deleg_1: running") == 2
    assert second == note


def test_unreadable_job_never_costs_the_tool_result(jobs, db):
    jobs.add(dispatched_at="not a time")

    requests, result = _run_turn(_make_agent(db, tool="terminal"), jobs, "go", [None], tool="terminal")

    assert result["final_response"] == "done"
    assert [_text(m) for m in requests[-1] if m["role"] == "tool"] == [RAW_RESULT]


def test_note_on_a_result_with_images_is_a_separate_text_part(jobs, db):
    jobs.add()
    agent = _make_agent(db)
    parts = [{"type": "text", "text": "shot"}, {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA"}}]
    agent._tool_result_content_for_active_model = lambda _name, _result: copy.deepcopy(parts)
    batch = SimpleNamespace(content="", tool_calls=[_tool_call("shot", "c1")])
    messages = []

    with patch("model_tools.handle_function_call", return_value=RAW_RESULT):
        agent._execute_tool_calls_sequential(batch, messages, "task")

    assert messages[0]["content"][:2] == parts
    assert _reports(messages) == [[("deleg_1", "running")]]
