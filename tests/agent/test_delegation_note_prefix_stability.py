"""Reporting on live background jobs must never change bytes the model was already sent, nor
what the rest of Hermes reads out of a stored tool result.

A provider caches a conversation up to the end of the last message. The job status used to be
added to the last message of each outgoing request only, so the next request sent that message
without it and the cached prefix stopped growing. Written into the result itself it stays put,
but then every reader that parses a stored result finds text the tool never returned. So the
result keeps the tool's own output and the exact bytes sent live beside it. These tests drive
whole turns and compare the requests that actually leave the agent with what was stored.
"""

import copy
import json
import re
import sqlite3
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agent.context_compressor import _summarize_tool_result
from agent.replay_cleanup import is_interrupted_tool_result
from batch_runner import _tool_call_succeeded
from gateway.media_repair import repair_explicit_computer_use_media_paths
from hermes_constants import get_hermes_home, hermes_home_key
from hermes_state import SessionDB
from run_agent import AIAgent
from tools import async_delegation, delegation_runtime_note
from tools.budget_config import BudgetConfig
from tools.delegate_tool_results import _looks_like_error_output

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
    assert get_hermes_home().resolve() == tmp_path / "hermes_test"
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


def _tool_call(name, call_id, arguments="{}"):
    return SimpleNamespace(id=call_id, type="function", function=SimpleNamespace(name=name, arguments=arguments))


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


def _run_turn(agent, jobs, prompt, steps, *, history=None, tool="web_search", output=None, errors=(),
              arguments=("{}",)):
    """Run one turn that makes ``len(steps)`` tool rounds and return ``(requests, result)``.

    Each step is ``None`` or a callable that changes a job while that round's tool runs. A request
    number in ``errors`` fails once before it is answered. Each round makes one call per ``arguments``."""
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
        return _response("", [_tool_call(tool, f"{prompt}-{next(calls)}", args) for args in arguments])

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


def _stored(db):
    """What the transcript holds as each tool result, as every reader of the session sees it."""
    return [m["content"] for m in db.get_messages_as_conversation(SESSION) if m["role"] == "tool"]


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

    before, _ = _run_turn(_make_agent(db), jobs, "first", [None, None],
                          arguments=('{"query": "a"}', '{"query": "b"}', '{"query": "c"}'))
    after, _ = _run_turn(_make_agent(db), jobs, "second", [None], history=_reload(db))

    _assert_append_only(before + after)
    reports = _reports(after[-1])
    assert len(reports) == 7
    assert sum(reports, []) == [("deleg_1", "running")]


def test_new_agent_on_a_reloaded_session_keeps_the_sent_prefix(jobs, db):
    jobs.add()
    before, _ = _run_turn(_make_agent(db), jobs, "first", [None, None])

    after, _ = _run_turn(
        _make_agent(db), jobs, "second", [None, lambda: jobs.set("stalling"), None], history=_reload(db))

    _assert_append_only(before + after)
    assert _reports(after[-1]) == [[("deleg_1", "running")], [], [], [("deleg_1", "stalling")], []]


def test_noted_tool_result_redacts_both_copies_in_json_snapshot(jobs, db, monkeypatch):
    jobs.add()
    monkeypatch.setattr("agent.redact._REDACT_ENABLED", True)
    secret = "sk-snapshot-fixture-9081726354"
    output = json.dumps({"output": f"OPENAI_API_KEY={secret}", "exit_code": 0})
    agent = _make_agent(db, tool="terminal")
    assert agent.logs_dir.resolve() == get_hermes_home() / "sessions"
    agent._session_json_enabled = True  # The legacy writer's internal opt-in.

    requests, result = _run_turn(agent, jobs, "go", [None], tool="terminal", output=output)

    snapshot = (agent.logs_dir / f"session_{SESSION}.json").read_text(encoding="utf-8")
    saved = next(m for m in json.loads(snapshot)["messages"] if m["role"] == "tool")
    assert secret not in snapshot
    assert "OPENAI_API_KEY=" in saved["content"] and "OPENAI_API_KEY=" in saved["api_content"]
    assert "- deleg_1: running" in saved["api_content"]
    live = next(m for m in result["messages"] if m["role"] == "tool")
    assert live["content"] == output and secret in live["api_content"]
    assert live["api_content"] == next(_text(m) for m in requests[-1] if m["role"] == "tool")


@pytest.mark.parametrize("action", ["ABORT", "IGNORE"], ids=["exception", "zero_rows"])
def test_noted_tool_result_defers_until_backfill_succeeds(jobs, db, action):
    jobs.add()
    # Fail only the sidecar write, leaving the first real tool row readable on reload.
    reject = "ABORT, 'fixture: backfill failed'" if action == "ABORT" else "IGNORE"
    with sqlite3.connect(db.db_path) as conn:
        conn.execute(f"""CREATE TRIGGER reject_note BEFORE UPDATE OF api_content ON messages
            WHEN OLD.tool_call_id = 'first-0' BEGIN SELECT RAISE({reject}); END""")

    output = '{"output": "ok", "exit_code": 0}'
    before, result = _run_turn(_make_agent(db, tool="terminal"), jobs, "first", [None],
                               tool="terminal", output=output)
    assert _stored(db) == [output]
    replayed = _reload(db)
    assert not any(m.get("api_content") for m in replayed if m["role"] == "tool")
    assert not any(m.get("api_content") for m in result["messages"] if m["role"] == "tool")
    assert [_text(m) for m in before[-1] if m["role"] == "tool"] == [output]

    after, _ = _run_turn(_make_agent(db, tool="terminal"), jobs, "second", [None, None],
                          history=replayed, tool="terminal", output=output)
    reloaded, _ = _run_turn(_make_agent(db, tool="terminal"), jobs, "third", [], history=_reload(db))
    assert _stored(db) == [output] * 3
    assert _reports(reloaded[-1]) == [[], [("deleg_1", "running")], []]
    _assert_append_only(before + after + reloaded)


@pytest.mark.parametrize("mode", ["pending", "disabled", "no_db"])
def test_note_preserves_unflushed_and_nonpersistent_results(jobs, db, mode):
    jobs.add()
    agent = _make_agent(None if mode == "no_db" else db)
    agent._persist_disabled = mode == "disabled"
    row = {"role": "tool", "content": RAW_RESULT, "tool_call_id": "fresh"}

    delegation_runtime_note.attach_delegation_note(agent, [row], [row], [RAW_RESULT])

    assert "- deleg_1: running" in row["api_content"]
    assert _stored(db) == []
    agent._flush_messages_to_session_db([row])
    persisted = [m for m in db.get_messages_as_conversation(SESSION) if m["role"] == "tool"]
    if mode == "pending":
        assert [(m["content"], m["api_content"]) for m in persisted] == [(RAW_RESULT, row["api_content"])]
    else:
        assert persisted == []


def test_unaddressable_persisted_result_keeps_its_previous_sidecar(jobs, db):
    jobs.add()
    agent = _make_agent(db)
    row = {"role": "tool", "content": RAW_RESULT, "tool_call_id": "fresh", "api_content": "already sent"}
    agent._flush_messages_to_session_db([row])
    del row["_row_id"]

    delegation_runtime_note.attach_delegation_note(agent, [row], [row], [RAW_RESULT])

    assert row["api_content"] == "already sent"
    assert next(m["api_content"] for m in _reload(db) if m["role"] == "tool") == "already sent"


def test_tool_free_turn_defers_progress_without_rewriting_history(jobs, db):
    before, _ = _run_turn(_make_agent(db), jobs, "first", [None])
    jobs.add()
    quiet, _ = _run_turn(_make_agent(db), jobs, "second", [], history=_reload(db))
    after, _ = _run_turn(_make_agent(db), jobs, "third", [None, None], history=_reload(db))

    _assert_append_only(before + quiet + after)
    assert not any("deleg_1" in _text(m) for m in quiet[-1])
    assert _reports(after[-1]) == [[], [("deleg_1", "running")], []]


def test_retry_resends_the_same_bytes(jobs, db):
    jobs.add()

    requests, result = _run_turn(_make_agent(db), jobs, "go", [None, None], errors={1, 2})

    assert result["final_response"] == "done"
    assert len(requests) == 5  # three answers, two of them after a failure
    _assert_append_only(requests)
    assert _reports(requests[-1]) == [[("deleg_1", "running")], []]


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
    assert _reports(requests[-1]) == [[("deleg_1", "running")], []]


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
    assert _reports(summary) == [[("deleg_1", "running")], []]
    # Strict providers reject any key that is not part of the chat schema.
    assert not any(key == "api_content" or key.startswith("display_") for message in summary for key in message)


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
    assert not any("api_content" in m for m in result["messages"] if m["role"] == "tool")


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


def test_an_interrupted_batch_carries_no_note(jobs, db):
    """Replay drops or rewrites an interrupted block, which would take the note with it."""
    interrupted = '{"output": "x\\n[Command interrupted]", "exit_code": 130}'
    jobs.add()
    first, _ = _run_turn(_make_agent(db, tool="terminal"), jobs, "one", [None], tool="terminal", output=interrupted)
    sent = [_text(m) for m in first[-1] if m["role"] == "tool"]
    assert sent == [interrupted] and is_interrupted_tool_result(sent[0])

    # The state was not dropped: the next ordinary result carries it.
    second, _ = _run_turn(_make_agent(db), jobs, "two", [None], history=_reload(db))
    assert [("deleg_1", "running")] in _reports(second[-1])


def test_state_is_told_again_only_when_the_model_can_no_longer_see_it(jobs, db):
    jobs.add()
    agent = _make_agent(db, tool="terminal")
    output = "a line of build output\n" * 40
    first, _ = _run_turn(agent, jobs, "first", [None], tool="terminal", output=output)
    note = next(_text(m) for m in first[-1] if m["role"] == "tool").removeprefix(output).strip()
    history, pruned = agent.context_compressor._prune_old_tool_results(_reload(db), protect_tail_count=0)
    summary = next(m["content"] for m in history if m["role"] == "tool")
    assert pruned == 1 and "build output" not in summary

    # The tool output quotes a real note, which must not pass for the harness having said it.
    requests, _ = _run_turn(_make_agent(db, tool="terminal"), jobs, "second", [None, None],
                            history=history, tool="terminal", output=note)

    old, first, second = [_text(m) for m in requests[-1] if m["role"] == "tool"]
    assert old == summary  # what pruning removed is not sent again
    assert first.startswith(note) and first.count("- deleg_1: running") == 2
    assert second == note


def test_unreadable_job_never_costs_the_tool_result(jobs, db):
    jobs.add(dispatched_at="not a time")

    requests, result = _run_turn(_make_agent(db, tool="terminal"), jobs, "go", [None], tool="terminal")

    assert result["final_response"] == "done"
    assert [_text(m) for m in requests[-1] if m["role"] == "tool"] == [RAW_RESULT]


def test_result_made_of_blocks_leaves_the_note_to_the_next_result(jobs, db):
    jobs.add()
    parts = [{"type": "text", "text": "shot"}, {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]
    contents = iter([parts, RAW_RESULT])
    agent = _make_agent(db, tool="terminal")
    agent._use_prompt_caching = False  # cache markers would sit on the parts compared below
    agent._model_supports_vision = lambda: True
    agent._tool_result_content_for_active_model = lambda _name, _result: copy.deepcopy(next(contents))

    requests, _ = _run_turn(agent, jobs, "go", [None, None], tool="terminal")

    _assert_append_only(requests)
    assert next(m["content"] for m in requests[-1] if m["role"] == "tool") == parts
    assert _reports(requests[-1]) == [[], [("deleg_1", "running")]]


CAPTURE = f"computer_use_{'a' * 32}.png"


@pytest.mark.parametrize("tool,output,read", [
    ("skills_list", '{"success": true, "skills": [], "count": 42}',
     lambda text: _summarize_tool_result("skills_list", "{}", text)),
    ("terminal", '{"error": "no such host"}', _tool_call_succeeded),
    ("terminal", '{"error": "no such host"}', _looks_like_error_output),
    ("terminal", '{"status": "failed"}', _looks_like_error_output),
    ("computer_use", json.dumps({"screenshot_path": f"/shots/{CAPTURE}"}),
     lambda text: repair_explicit_computer_use_media_paths(
         f"MEDIA:/elsewhere/{CAPTURE}", [{"role": "tool", "name": "computer_use", "content": text}])),
    ("image_generate", '{"success": true, "image": "/x/a.png"}', lambda text: json.loads(text)["image"]),
], ids=["skills_list_summary", "batch_runner_error", "delegate_error", "delegate_failed_status",
        "computer_use_path", "media_result"])
def test_readers_of_a_stored_result_answer_as_with_no_job(jobs, db, tool, output, read):
    # One call only: Hermes appends a loop warning to a repeated identical read, job or no job.
    jobs.add()
    requests, _ = _run_turn(_make_agent(db, tool=tool), jobs, "go", [None], tool=tool, output=output)

    assert _reports(requests[-1]) == [[("deleg_1", "running")]]
    assert read(_stored(db)[0]) == read(output)


def test_clarify_answer_survives_compaction_while_a_job_runs(jobs, db):
    jobs.add()
    agent = _make_agent(db, tool="clarify")
    agent.clarify_callback = lambda question, choices, **_: "the blue one"

    requests, _ = _run_turn(
        agent, jobs, "go", [None], tool="clarify", arguments=['{"question": "Which colour?"}'])

    assert _reports(requests[-1]) == [[("deleg_1", "running")]]
    assert "the blue one" in _summarize_tool_result("clarify", "{}", _stored(db)[0])


def test_mission_control_links_a_child_session_while_a_job_runs(jobs, db, tmp_path, monkeypatch):
    import plugins.mission_control.server as server

    monkeypatch.setattr(server, "MAIN_DB", str(tmp_path / "state.db"))
    monkeypatch.setattr(server, "PROFILE_GLOB", str(tmp_path / "profiles" / "*" / "state.db"))
    jobs.add()

    requests, _ = _run_turn(_make_agent(db, tool="terminal"), jobs, "go", [None], tool="terminal",
                            output=json.dumps({"output": "started\nsession_id: child-1\n", "exit_code": 0}))

    assert _reports(requests[-1]) == [[("deleg_1", "running")]]
    claims = server._lineage_terminal_claims(server.discover_dbs(), 0, time.time() + 60)
    assert [parent for _profile, parent in claims["child-1"]] == [SESSION]


@pytest.mark.parametrize("output", [
    '{"a": {"b": [1, 2, {"c": null}]}, "text": "line\\nline"}', '[{"id": 1}, {"id": 2}]', '"just a string"', "42",
    '{\n  "pretty": "printed"\n}\n',
], ids=["object", "array", "string", "number", "trailing_newline"])
def test_any_json_result_is_stored_as_returned_while_the_request_carries_the_note(jobs, db, output):
    jobs.add()

    before, result = _run_turn(
        _make_agent(db, tool="terminal"), jobs, "first", [None, None], tool="terminal", output=output)
    after, _ = _run_turn(_make_agent(db, tool="terminal"), jobs, "second", [lambda: jobs.set("stalling"), None],
                         history=_reload(db), tool="terminal", output=output)

    assert [m["content"] for m in result["messages"] if m["role"] == "tool"] == [output] * 2
    assert _stored(db) == [output] * 4
    _assert_append_only(before + after)
    assert _reports(after[-1]) == [[("deleg_1", "running")], [], [("deleg_1", "stalling")], []]


def test_result_trimmed_to_the_turn_budget_is_sent_trimmed_with_the_note(jobs, db, monkeypatch):
    monkeypatch.setattr(
        "agent.tool_executor._budget_for_agent", lambda _agent: BudgetConfig(turn_budget=2000, preview_size=500))
    jobs.add()

    before, _ = _run_turn(
        _make_agent(db, tool="terminal"), jobs, "first", [None], tool="terminal", output="x" * 5000)
    after, _ = _run_turn(_make_agent(db, tool="terminal"), jobs, "second", [None],
                         history=_reload(db), tool="terminal")

    sent = next(_text(m) for m in before[-1] if m["role"] == "tool")
    assert sent.startswith("x" * 500) and "x" * 501 not in sent
    assert _reports(after[-1]) == [[("deleg_1", "running")], []]
    _assert_append_only(before + after)


@pytest.mark.parametrize("late_text,expected", [
    ("steer", "make it blue"), ("run_budget", "Run time budget nearly exhausted"),
], ids=["steer", "run_budget"])
def test_text_added_after_the_note_reaches_the_model(jobs, late_text, expected):
    """Both land on the newest result between the tool round and the next request."""
    jobs.add()
    agent = _make_agent(None, tool="terminal", run_budget_seconds=3600)

    def before_request(number, _previous):
        if number == 2 and late_text == "steer":
            agent.steer(expected)
        elif number == 2:
            agent._run_budget_started_at -= 3500

    agent.step_callback = before_request
    requests, _ = _run_turn(agent, jobs, "go", [None, None], tool="terminal")

    noted = next(_text(m) for m in requests[1] if m["role"] == "tool")
    assert expected in noted.partition("- deleg_1: running")[2]
    assert _reports(requests[-1]) == [[("deleg_1", "running")], []]
    _assert_append_only(requests)


@pytest.mark.parametrize("route", ["gateway_branch", "cli_branch", "transcript_append", "export_import"])
def test_copied_history_keeps_the_sent_text(jobs, db, monkeypatch, route):
    from cli import HermesCLI
    from gateway.session import SessionStore
    from gateway.slash_commands_session import _branch_row

    jobs.add()
    before, _ = _run_turn(_make_agent(db), jobs, "first", [None, None])
    rows, copy_id = db.get_messages_as_conversation(SESSION), "copy"
    if route == "export_import":
        assert db.import_sessions([{**db.export_session(SESSION), "id": copy_id}])["imported"] == 1
    elif route == "cli_branch":
        monkeypatch.setattr("cli._sync_process_session_id", lambda _session_id: None)
        cli = MagicMock(_agent_running=False, _session_db=db, session_id=SESSION, model="test/model",
                        max_turns=9, reasoning_config=None, agent=None, conversation_history=rows)
        HermesCLI._handle_branch_command(cli, "/branch")
        copy_id = cli.session_id
    else:
        db.create_session(session_id=copy_id, source="cli", model="test/model")
        if route == "gateway_branch":
            db.append_messages_batch(copy_id, [_branch_row(row) for row in rows], chunk_rows=500)
        else:
            store = SimpleNamespace(_db_for_session_id=lambda _session_id: db)
            for row in rows:
                SessionStore._append_transcript_message(store, copy_id, row)

    copied = db.get_messages_as_conversation(copy_id)
    assert copy_id != SESSION
    assert _stored(db) == [m["content"] for m in copied if m["role"] == "tool"] != []
    agent = _make_agent(db)
    agent.session_id = copy_id
    after, _ = _run_turn(agent, jobs, "second", [None], history=copied)

    _assert_append_only(before + after)
    assert _reports(before[-1])[0] == [("deleg_1", "running")]
