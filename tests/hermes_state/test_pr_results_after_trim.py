"""``find_pr_url_messages`` returns a shortened tool result once, in full, where the chat has it.

The caller takes the last match of a session, and a trim stores the full text behind the whole chat.
"""

from __future__ import annotations

import pytest

from tests.agent.test_api_content_sidecar import wire_env  # noqa: F401
from tests.agent.test_cold_cache_trim import (
    _HOUR, _noted, _only_turn_requests, _small_rounds, _store, _trim,  # noqa: F401
)
from tests.agent.test_trim_after_rotation import _compact

_OLD = "https://github.com/acme/app/pull/1\n" + "x" * 12_000
_DROPPED = "https://github.com/acme/app/pull/2"
_NEWEST = "https://github.com/acme/app/PULL/3"


def _pr_chat(env) -> None:
    def pr(n, text):
        return [(f"call_{n}", "terminal", {"command": f"gh pr view {n}"}, text)]

    _store(env, [pr(0, _OLD), *_small_rounds(1, 1), pr(2, _DROPPED), *_small_rounds(3, 3), pr(6, _NEWEST)], _HOUR)


def _found(env, *more) -> list:
    return [(m["session_id"], m["content"]) for m in env[2].find_pr_url_messages([env[3], *more])]


def test_a_shortened_result_keeps_its_place_and_its_text(wire_env):  # noqa: F811
    _pr_chat(wire_env)
    sid, before = wire_env[3], _found(wire_env)
    assert before == [(sid, _OLD), (sid, _DROPPED), (sid, _NEWEST)]
    assert _noted({"messages": _trim(wire_env)}) == [0]
    assert _found(wire_env) == before


@pytest.mark.parametrize("in_place", [True, False], ids=["in place", "rotation"])
def test_a_compaction_does_not_repeat_a_shortened_result(wire_env, in_place):  # noqa: F811
    """Its archived note, its live note and an archived full copy are all the same result."""
    _pr_chat(wire_env)
    history = wire_env[2].get_messages_as_conversation(wire_env[3], include_row_ids=True)
    assert _trim(wire_env)
    after, _ = _compact(wire_env, messages=None if in_place else history, in_place=in_place)
    for sid in {wire_env[3], after[3]}:
        found = [content for owner, content in _found(wire_env, after[3]) if owner == sid]
        assert found.count(_OLD) == 1 and found[-1] == _NEWEST


def test_an_undone_shortened_result_is_found_once(wire_env):  # noqa: F811
    _pr_chat(wire_env)
    before = _found(wire_env)
    assert _trim(wire_env)
    wire_env[2].rewind_user_turn(wire_env[3], 0)
    assert _found(wire_env) == before


def test_an_unshortened_compacted_chat_still_returns_every_stored_copy(wire_env):  # noqa: F811
    _pr_chat(wire_env)
    sid = wire_env[3]
    _compact(wire_env, in_place=True)
    stored = wire_env[2]._read_all(
        "SELECT session_id, content FROM messages WHERE role = 'tool' AND content LIKE '%/pull/%' ORDER BY id", ())
    assert _found(wire_env) == [tuple(row) for row in stored]
    assert _found(wire_env).count((sid, _OLD)) == 2
