"""Files saved beside the store hold the full results of a trimmed chat, or are not written at all.

A trajectory and a session snapshot are read without the store, where the call in a trim note leads nowhere.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from copy import deepcopy

import pytest

from tests.agent.test_api_content_sidecar import wire_env  # noqa: F401
from tests.agent.test_cold_cache_trim import (  # noqa: F401
    _HOUR, _NOTE, _RESULTS, _agent, _noted, _only_turn_requests, _run, _seed, _sql, _trim,
)
from tests.agent.test_trim_after_rotation import _compact, _notes


@pytest.fixture()
def saving(wire_env, tmp_path, monkeypatch):  # noqa: F811
    """The env, an agent that saves both files, and a function that returns the text of each file, by kind."""
    monkeypatch.chdir(tmp_path)  # a trajectory goes to the working directory
    agent = _agent(wire_env)
    agent.save_trajectories = True
    agent._session_json_enabled = True

    def saved() -> dict:
        found = {"trajectory": [*tmp_path.glob("*.jsonl")], "snapshot": [*agent.logs_dir.glob("session_*.json")]}
        return {kind: path.read_text(encoding="utf-8") for kind, paths in found.items() for path in paths}

    assert not saved()
    return wire_env, agent, saved


def _tool_texts(messages) -> list:
    return [m["content"] for m in messages if m["role"] == "tool"]


def _warnings(caplog) -> list:
    return [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING and "not saved" in r.getMessage()]


def test_both_files_hold_the_full_results_and_the_chat_keeps_its_notes(saving):
    env, agent, saved = saving
    _seed(env, _HOUR)
    [request], result = _run(env, agent=agent)
    assert _noted(request) == [0, 4]
    live = _tool_texts(result["messages"])
    assert [n for n, text in enumerate(live) if _NOTE.search(text)] == [0, 4]

    files = saved()
    assert set(files) == {"trajectory", "snapshot"}
    assert _tool_texts(json.loads(files["snapshot"])["messages"]) == _RESULTS
    for text in files.values():
        assert _RESULTS[0] in text and _RESULTS[4] in text and not _NOTE.search(text)

    before = deepcopy(result["messages"])
    agent._save_session_log(result["messages"])
    agent._save_trajectory(result["messages"], "continue with deploy", True)
    assert result["messages"] == before


@pytest.mark.parametrize("in_place", [False, True], ids=["rotation", "in place"])
def test_the_files_stay_full_after_a_compaction(saving, caplog, in_place):
    """A compaction stores the notes again, for a rotation under another session."""
    env, agent, saved = saving
    _seed(env, _HOUR)
    assert _trim(env)
    after, live = _compact(env, agent, in_place=in_place)
    assert len(_notes(after)) == 2
    _run(after, "go on", agent=agent, history=live)
    files = saved()
    assert set(files) == {"trajectory", "snapshot"} and not _warnings(caplog)
    for text in files.values():
        assert _RESULTS[0] in text and _RESULTS[4] in text and not _NOTE.search(text)


def test_a_chat_without_notes_is_saved_without_a_lookup(saving, monkeypatch, caplog):
    env, agent, saved = saving
    _seed(env, 0)

    def refuse(*_args):
        raise AssertionError("looked up a chat without notes")

    monkeypatch.setattr(env[2], "materialize_trimmed_history", refuse)
    _run(env, agent=agent)
    files = saved()
    assert set(files) == {"trajectory", "snapshot"} and not _warnings(caplog)
    assert _tool_texts(json.loads(files["snapshot"])["messages"]) == _RESULTS


@pytest.mark.parametrize("reason", ["original missing", "store unreadable"])
def test_a_result_that_cannot_be_read_ends_the_save_and_not_the_turn(saving, monkeypatch, caplog, reason):
    env, agent, saved = saving
    _seed(env, _HOUR)
    assert _trim(env)
    if reason == "original missing":
        _sql(env, "DELETE FROM messages WHERE active = 0")
    else:
        def fail(*_args):
            raise sqlite3.OperationalError("disk I/O error")
        monkeypatch.setattr(env[2], "materialize_trimmed_history", fail)
    _, result = _run(env, agent=agent)
    assert result["final_response"] == "done" and result["completed"]
    assert env[2].get_messages(env[3])[-1]["content"] == "done"
    assert saved() == {}
    warnings = _warnings(caplog)
    assert all(env[3] in text for text in warnings)
    assert any("trajectory" in text for text in warnings) and any("snapshot" in text for text in warnings)


def test_an_agent_without_a_store_saves_no_note(saving, caplog):
    env, agent, saved = saving
    _seed(env, _HOUR)
    messages = _trim(env)
    agent._session_db = None
    agent._save_session_log(messages)
    agent._save_trajectory(messages, "continue with deploy", True)
    assert saved() == {}
    assert len(_warnings(caplog)) == 2 and all(agent.session_id in text for text in _warnings(caplog))
