"""Per-call LLM progress events (agent side).

Every real model API call — each turn-loop iteration and each retry of a
failed call — queues one ``llm.calling`` tool-progress event carrying the
model and the 1-based attempt, so chat surfaces can render
``📤 Sending to LLM provider (<model>[, retry N])`` while the request is
in flight. Display-only: subagents stay silent (children report through
the delegation channel) and auxiliary LLM calls never pass the emit site.
"""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from tests.agent.test_413_compression import (
    _make_tool_defs,
    _mock_response,
    _new_test_agent,
)


@pytest.fixture(autouse=True)
def _no_retry_sleep(monkeypatch):
    """Retry/backoff sleeps assert behavior, not timing (same posture as the
    compression-retry tests the agent fixture is borrowed from)."""
    import time as _time

    monkeypatch.setattr(_time, "sleep", lambda *_a, **_k: None)
    from agent import retry_utils as _retry_utils

    monkeypatch.setattr(_retry_utils, "jittered_backoff", lambda *a, **k: 0.0)


def _tool_call_response():
    tc = SimpleNamespace(
        id="tc1", type="function",
        function=SimpleNamespace(name="web_search", arguments='{"query":"x"}'),
    )
    return _mock_response(content=None, finish_reason="stop", tool_calls=[tc])


def _run(agent, responses):
    events = []
    agent.tool_progress_callback = lambda *a, **k: events.append(a)
    agent.client.chat.completions.create.side_effect = responses
    with (
        patch("model_tools.handle_function_call", return_value="ok"),
        patch.object(agent, "_persist_session"),
        patch.object(agent, "_save_trajectory"),
        patch.object(agent, "_cleanup_task_resources"),
    ):
        result = agent.run_conversation("hello")
    return result, [e for e in events if e[0] == "llm.calling"]


def test_one_event_per_model_call_across_iterations():
    agent = _new_test_agent()
    agent.model = "vendor/test-model"

    result, calls = _run(agent, [_tool_call_response(), _mock_response(content="done")])

    assert result["completed"] is True
    assert agent.client.chat.completions.create.call_count == 2
    assert [(c[3]["model"], c[3]["attempt"]) for c in calls] == [("vendor/test-model", 1)] * 2


def test_retry_of_a_failed_call_numbers_the_attempt():
    agent = _new_test_agent()
    agent.model = "vendor/test-model"
    err = Exception("upstream broke")
    err.status_code = 500

    result, calls = _run(agent, [err, _mock_response(content="recovered")])

    assert result["completed"] is True
    assert [c[3]["attempt"] for c in calls] == [1, 2]


def test_subagent_turns_stay_silent():
    agent = _new_test_agent()
    agent.platform = "subagent"

    result, calls = _run(agent, [_mock_response(content="hi")])

    assert result["completed"] is True
    assert calls == []
