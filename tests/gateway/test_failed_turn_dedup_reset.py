"""Regression for papercut pc_feb7518a91c5: closing a failed turn must advance the
repeat-read dedup.

A failed gateway turn persists only the user row plus a failure notice; the turn's tool
rows (skill_view/read_file content) are dropped. The repeat-read ledger is process-wide
and keyed by session id, so without a reset the next turn's skill_view returns the
"unchanged" stub for content the transcript no longer holds (real incident: session
20261215_192056_0fecc0, three stub answers behind a [SKILL_PRUNED] placeholder).
"""

import asyncio

import pytest

from gateway.run_turn import GatewayTurnMixin
from tools.skills_tool_dedup import (
    _check_skill_view_dedup,
    _record_skill_view,
    reset_skill_view_dedup,
)


class _TailStore:
    """Minimal async store double for the boundary tail gate."""

    def __init__(self, tail):
        self.tail = tail
        self.appended = []

    async def transcript_tail_role(self, session_id):
        return self.tail

    async def append_to_transcript(self, session_id, row):
        self.appended.append(row)


@pytest.fixture(autouse=True)
def _clean_ledger():
    reset_skill_view_dedup()
    yield
    reset_skill_view_dedup()


def _record(tmp_path, session, name):
    src = tmp_path / f"{name}-SKILL.md"
    src.write_text(f"# {name}\ncontent for {name}\n", encoding="utf-8")
    _record_skill_view(session, name, None,
                       {"success": True, "name": name, "_source_path": str(src)})


def _runner(tail):
    runner = object.__new__(GatewayTurnMixin)
    runner.async_session_store = _TailStore(tail)
    return runner


@pytest.mark.parametrize("tail", ["user", "assistant"])
def test_close_failed_turn_resets_skill_view_dedup(tmp_path, tail):
    _record(tmp_path, "session-S", "demo-skill")
    _record(tmp_path, "session-OTHER", "other-skill")
    # Baseline: both sessions dedup before the failed turn is closed.
    assert _check_skill_view_dedup("session-S", "demo-skill", None) is not None
    assert _check_skill_view_dedup("session-OTHER", "other-skill", None) is not None

    runner = _runner(tail)
    asyncio.run(runner._hmwa_close_failed_turn("session-S", "notice"))

    # The failed turn's tool rows were dropped: the next view must serve full content.
    # This must hold even when the tail is already closed ("assistant") — a platform
    # redelivery that skips the boundary row still dropped the tool rows.
    assert _check_skill_view_dedup("session-S", "demo-skill", None) is None
    # A different session's ledger is untouched.
    assert _check_skill_view_dedup("session-OTHER", "other-skill", None) is not None
    # Boundary-row contract is unchanged: append only on an open user tail.
    assert bool(runner.async_session_store.appended) == (tail == "user")


def test_persist_context_overflow_resets_dedup_without_transcript_writes(tmp_path):
    """Context-overflow failures persist nothing and never reach _hmwa_close_failed_turn,
    but their tool rows are dropped all the same — the dedup must advance there too."""
    from gateway.config import GatewayConfig, Platform
    from gateway.platforms.event import MessageEvent
    from gateway.run import GatewayRunner
    from gateway.session import SessionSource, SessionStore

    async def check():
        store = SessionStore(tmp_path / "sessions", GatewayConfig())
        runner = object.__new__(GatewayRunner)
        runner.session_store = store
        runner._session_db = object()  # agent_persisted defaults True

        async def noop(*args, **kwargs):
            return None

        runner._refresh_agent_cache_message_count = noop
        source = SessionSource(platform=Platform.DISCORD, chat_id="overflow", user_id="u")
        entry = store.get_or_create_session(source)
        sid = entry.session_id
        _record(tmp_path, sid, "demo-skill")
        assert _check_skill_view_dedup(sid, "demo-skill", None) is not None

        failed = {"failed": True, "final_response": "", "error": "context length exceeded",
                  "messages": [], "history_offset": 0, "last_prompt_tokens": 0}
        await runner._hmwa_persist_turn_transcript(
            event=MessageEvent(text="hi", source=source, message_id="m-9"),
            source=source, session_entry=entry, session_key=entry.session_key,
            agent_result=failed, agent_messages=[],
            prepared=runner._PreparedTurn([], "", "hi", None, None, None, sid, "o"),
            response="", agent_failed_early=True, hidden_reasoning_incomplete=False,
            is_context_overflow_failure=True,
        )
        assert _check_skill_view_dedup(sid, "demo-skill", None) is None
        # Overflow must not grow the transcript — no user row, no boundary.
        db = store._db_for_session_id(sid)
        assert [m["role"] for m in db.get_messages(sid)] == []
        db.close()

    asyncio.run(check())
