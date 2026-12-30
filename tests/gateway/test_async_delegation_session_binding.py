"""Gateway-side session binding for async delegations (#57498, #55578).

Three invariants on the messaging-gateway surface, mirroring the TUI rules:

1. Completions are pinned to the spawning session (contributor commit).
2. A dead/ended spawning session is never resurrected: the injection is
   dropped, fail-closed (never rerouted to the peer's current session).
3. /new interrupts the old conversation's in-flight async delegations.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import tools.async_delegation as ad


@pytest.fixture(autouse=True)
def _reset_async_delegation():
    ad._reset_for_tests()
    yield
    ad._reset_for_tests()


def _seed_record(delegation_id, session_key="", parent_session_id="", status="running"):
    fn = MagicMock()
    with ad._records_lock:
        ad._records[delegation_id] = {
            "delegation_id": delegation_id,
            "status": status,
            "session_key": session_key,
            "parent_session_id": parent_session_id,
            "interrupt_fn": fn,
        }
    return fn


class TestInterruptForSessionByParentId:
    def test_parent_session_id_selector(self):
        mine = _seed_record("d1", session_key="agent:main:discord:dm:1", parent_session_id="sess_old")
        other = _seed_record("d2", session_key="agent:main:discord:dm:2", parent_session_id="sess_other")
        n = ad.interrupt_for_session(parent_session_id="sess_old")
        assert n == 1
        mine.assert_called_once()
        other.assert_not_called()


class TestGatewayPinningFailsClosed:
    """The gateway must follow only verified compression continuations."""

    @staticmethod
    def _entry(session_id):
        from datetime import datetime

        from gateway.config import Platform
        from gateway.session import SessionEntry

        return SessionEntry(
            session_key="agent:main:discord:group:-100:4",
            session_id=session_id,
            created_at=datetime.now(),
            updated_at=datetime.now(),
            platform=Platform.DISCORD,
            chat_type="group",
        )

    def _make_runner(
        self,
        rows,
        *,
        compression_tip=None,
        compression_error=None,
        switched_entry=None,
    ):
        from gateway.run import GatewayRunner
        from gateway.session import AsyncSessionStore

        runner = object.__new__(GatewayRunner)
        db = MagicMock()
        db.get_session = AsyncMock(side_effect=lambda session_id: rows.get(session_id))
        db.get_compression_tip = AsyncMock(
            return_value=compression_tip,
            side_effect=compression_error,
        )
        runner._session_db = db
        runner.session_store = MagicMock()
        runner.session_store.switch_session = MagicMock(return_value=switched_entry)
        runner.session_store.advance_compression_session = MagicMock(
            return_value=switched_entry
        )
        runner._async_session_store = AsyncSessionStore(runner.session_store)
        return runner

    @staticmethod
    def _assert_no_route_change(runner):
        getattr(runner.session_store, "switch_session").assert_not_called()
        getattr(
            runner.session_store, "advance_compression_session"
        ).assert_not_called()


    @pytest.mark.asyncio
    async def test_live_spawning_session_rebinds_from_different_route(self):
        current = self._entry("sess_current")
        pinned = self._entry("sess_live")
        runner = self._make_runner(
            {"sess_live": {"id": "sess_live", "ended_at": None}},
            switched_entry=pinned,
        )

        resolved = await runner._resolve_async_delegation_session(
            current, "sess_live"
        )

        assert resolved is pinned
        getattr(runner.session_store, "switch_session").assert_called_once_with(
            current.session_key, "sess_live", expected_session_id=current.session_id,
        )

    @pytest.mark.asyncio
    async def test_non_compression_ended_parent_drops(self):
        current = self._entry("sess_old")
        runner = self._make_runner(
            {
                "sess_old": {
                    "id": "sess_old",
                    "ended_at": "2026-07-08T00:00:00",
                    "end_reason": "session_reset",
                }
            }
        )

        resolved = await runner._resolve_async_delegation_session(
            current, "sess_old"
        )

        assert resolved is None
        self._assert_no_route_change(runner)


    @pytest.mark.asyncio
    async def test_intermediate_compression_route_advances_to_same_live_tip(self):
        current = self._entry("sess_middle")
        tip = self._entry("sess_tip")
        runner = self._make_runner(
            {
                "sess_parent": {
                    "id": "sess_parent",
                    "ended_at": "2026-07-08T00:00:00",
                    "end_reason": "compression",
                },
                "sess_middle": {
                    "id": "sess_middle",
                    "ended_at": "2026-07-08T00:01:00",
                    "end_reason": "compression",
                    "parent_session_id": "sess_parent",
                },
                "sess_tip": {
                    "id": "sess_tip",
                    "ended_at": None,
                    "parent_session_id": "sess_middle",
                },
            },
            compression_tip="sess_tip",
            switched_entry=tip,
        )

        resolved = await runner._resolve_async_delegation_session(
            current, "sess_parent"
        )

        assert resolved is tip
        getattr(
            runner.session_store, "advance_compression_session"
        ).assert_called_once_with(current.session_key, "sess_middle", "sess_tip")

    @pytest.mark.asyncio
    async def test_compression_parent_follows_real_sessiondb_lineage(self, tmp_path):
        from gateway.run import GatewayRunner
        from gateway.session import AsyncSessionStore
        from hermes_state import AsyncSessionDB, SessionDB

        session_db = SessionDB(db_path=tmp_path / "state.db")
        session_db.create_session("sess_parent", source="discord")
        session_db.end_session("sess_parent", end_reason="compression")
        session_db.create_session(
            "sess_tip",
            source="discord",
            parent_session_id="sess_parent",
        )

        current = self._entry("sess_parent")
        tip = self._entry("sess_tip")
        runner = object.__new__(GatewayRunner)
        runner._session_db = AsyncSessionDB(session_db)
        runner.session_store = MagicMock()
        runner.session_store.switch_session = MagicMock(return_value=tip)
        runner.session_store.advance_compression_session = MagicMock(return_value=tip)
        runner._async_session_store = AsyncSessionStore(runner.session_store)

        resolved = await runner._resolve_async_delegation_session(
            current, "sess_parent"
        )

        assert resolved is tip
        getattr(
            runner.session_store, "advance_compression_session"
        ).assert_called_once_with(current.session_key, "sess_parent", "sess_tip")


class TestSubagentPinResolvesToDelegator:
    """A completion pinned to a delegated subagent's session belongs to the conversation that
    delegated it: the chat route must never move onto the subagent's own session. Real SessionDB
    rows; the route store is a recorder that would accept any move."""

    @pytest.fixture
    def db(self, tmp_path):
        from hermes_state import SessionDB

        session_db = SessionDB(db_path=tmp_path / "state.db")
        session_db.create_session("chat", source="discord")
        yield session_db
        session_db.close()

    @staticmethod
    def _entry(session_id):
        return TestGatewayPinningFailsClosed._entry(session_id)

    @pytest.fixture
    def runner(self, db):
        from gateway.run import GatewayRunner
        from gateway.session import AsyncSessionStore
        from hermes_state import AsyncSessionDB

        runner = object.__new__(GatewayRunner)
        runner._session_db = AsyncSessionDB(db)
        runner.session_store = MagicMock()
        runner.session_store.switch_session = MagicMock(
            side_effect=lambda key, target, **_: self._entry(target)
        )
        runner.session_store.advance_compression_session = MagicMock(
            side_effect=lambda key, prior, target: self._entry(target)
        )
        runner._async_session_store = AsyncSessionStore(runner.session_store)
        return runner

    @staticmethod
    def _delegate(db, session_id, delegated_from, *, parent=None):
        db.create_session(
            session_id,
            source="subagent",
            parent_session_id=parent or delegated_from,
            model_config={"_delegate_from": delegated_from},
        )

    @staticmethod
    async def _resolve_and_classify(runner, current, pinned):
        """Both consumers of the pin, bounded so an endless marker walk fails instead of hanging."""
        import asyncio

        resolved = await asyncio.wait_for(
            runner._resolve_async_delegation_session(current, pinned), 10
        )
        verdict = await asyncio.wait_for(runner._classify_completion_target(pinned), 10)
        return resolved.session_id if resolved is not None else None, verdict

    @staticmethod
    def _assert_no_route_change(runner):
        TestGatewayPinningFailsClosed._assert_no_route_change(runner)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("pinned", ["child", "grandchild"])
    async def test_live_subagent_pin_stays_on_the_delegating_chat(self, db, runner, pinned):
        self._delegate(db, "child", "chat")
        self._delegate(db, "grandchild", "child")

        outcome = await self._resolve_and_classify(runner, self._entry("chat"), pinned)

        assert outcome == ("chat", "deliver")
        self._assert_no_route_change(runner)

    @pytest.mark.asyncio
    async def test_compressed_chat_receives_subagent_pin_on_its_live_continuation(self, db, runner):
        self._delegate(db, "child", "chat")
        db.end_session("chat", end_reason="compression")
        db.create_session("chat-tip", source="discord", parent_session_id="chat")
        current = self._entry("chat")

        outcome = await self._resolve_and_classify(runner, current, "child")

        assert outcome == ("chat-tip", "deliver")
        runner.session_store.advance_compression_session.assert_called_once_with(
            current.session_key, "chat", "chat-tip"
        )
        runner.session_store.switch_session.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("pinned", ["child", "child-tip"])
    async def test_compressed_subagent_pin_stays_on_the_delegating_chat(self, db, runner, pinned):
        """A subagent's compression continuation keeps the marker of the delegating chat."""
        self._delegate(db, "child", "chat")
        db.end_session("child", end_reason="compression")
        self._delegate(db, "child-tip", "chat", parent="child")

        outcome = await self._resolve_and_classify(runner, self._entry("chat"), pinned)

        assert outcome == ("chat", "deliver")
        self._assert_no_route_change(runner)

    @pytest.mark.asyncio
    async def test_subagent_pin_of_a_user_closed_chat_is_terminal(self, db, runner):
        """The subagent row is still live after /new; the closed chat decides."""
        self._delegate(db, "child", "chat")
        db.end_session("chat", end_reason="new_session")
        db.create_session("chat-after-new", source="discord")

        outcome = await self._resolve_and_classify(runner, self._entry("chat-after-new"), "child")

        assert outcome == (None, "terminal")
        self._assert_no_route_change(runner)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("pinned", ["branch", "branch-child"])
    async def test_branch_owns_its_pins(self, db, runner, pinned):
        """/branch children share parent_session_id with subagents but are conversations: a pin on
        one, or on a subagent it delegated, re-pins the route to the branch and never walks on to
        the session it was branched from."""
        db.create_session(
            "branch",
            source="discord",
            parent_session_id="chat",
            model_config={"_branched_from": "chat"},
        )
        self._delegate(db, "branch-child", "branch")
        current = self._entry("chat")

        outcome = await self._resolve_and_classify(runner, current, pinned)

        assert outcome == ("branch", "deliver")
        runner.session_store.switch_session.assert_called_once_with(
            current.session_key, "branch", expected_session_id="chat"
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("raw", ["{not json", "[]", "", '{"_delegate_from": 7}'])
    async def test_malformed_model_config_carries_no_marker(self, db, runner, raw):
        db.create_session("other", source="discord")
        db._execute_write(
            lambda conn: conn.execute("UPDATE sessions SET model_config = ? WHERE id = 'other'", (raw,))
        )

        outcome = await self._resolve_and_classify(runner, self._entry("chat"), "other")

        assert outcome == ("other", "deliver")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("marker", ["__orphaned__", "looped"])
    async def test_subagent_without_an_owning_conversation_fails_closed(self, db, runner, marker):
        """The owner row is gone, or the markers loop: nobody may receive the completion."""
        db.create_session("child", source="subagent", model_config={"_delegate_from": marker})
        db.create_session("looped", source="subagent", model_config={"_delegate_from": "child"})

        outcome = await self._resolve_and_classify(runner, self._entry("chat"), "child")

        assert outcome == (None, "terminal")
        self._assert_no_route_change(runner)

    @pytest.mark.asyncio
    async def test_failed_owner_lookup_drops_the_injection_and_retries_the_delivery(self, db, runner):
        """A DB error on any hop is uncertainty, not a missing owner."""
        import sqlite3

        self._delegate(db, "child", "chat")
        read_row = db.get_session

        def owner_unreadable(session_id):
            if session_id == "chat":
                raise sqlite3.OperationalError("database is locked")
            return read_row(session_id)

        with patch.object(db, "get_session", owner_unreadable):
            outcome = await self._resolve_and_classify(runner, self._entry("chat"), "child")

        assert outcome == (None, "retry")
        self._assert_no_route_change(runner)


class TestResetHandlerInterruptsDelegations:
    def test_reset_command_calls_interrupt_for_session(self):
        """The /new handler must sever the old conversation's delegations."""
        import inspect
        from gateway import slash_commands

        src = inspect.getsource(slash_commands.GatewaySlashCommandsMixin._handle_reset_command)
        assert "interrupt_for_session" in src
        assert "session_reset" in src


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["none", "revoke", "replace"])
async def test_pending_pin_respects_concurrent_boundary(tmp_path, boundary):
    """A non-compression re-pin that resolved its row across an await must not move the route
    after the run was invalidated (/stop) or the route was replaced (/new, /resume) meanwhile;
    an undisturbed pin still lands. Real store + real resolver; the DB lookup is event-gated.
    Scenario by the #113690 reporter."""
    import asyncio
    from types import SimpleNamespace

    from gateway.config import GatewayConfig, Platform
    from gateway.run import GatewayRunner
    from gateway.session import AsyncSessionStore, SessionSource, SessionStore

    store = SessionStore(tmp_path / "sessions", GatewayConfig())
    source = SessionSource(platform=Platform.DISCORD, chat_id="test-chat", chat_type="dm", user_id="test-user")
    entry = store.get_or_create_session(source)
    runner = object.__new__(GatewayRunner)
    runner.session_store = store
    runner._async_session_store = AsyncSessionStore(store)
    generation = runner._begin_session_run_generation(entry.session_key)
    entered, release = asyncio.Event(), asyncio.Event()

    async def get_session(session_id):
        entered.set()
        await release.wait()
        return {"id": session_id, "ended_at": None}

    runner._session_db = SimpleNamespace(get_session=AsyncMock(side_effect=get_session))
    task = asyncio.create_task(runner._resolve_async_delegation_session(entry, "test-pinned"))
    await asyncio.wait_for(entered.wait(), 3)
    expected = "test-pinned"
    if boundary != "none":
        runner._invalidate_session_run_generation(entry.session_key, reason="test boundary")
        assert not runner._is_session_run_current(entry.session_key, generation)
        expected = entry.session_id
    if boundary == "replace":
        store.switch_session(entry.session_key, "test-replacement")
        expected = "test-replacement"
    release.set()
    result = await asyncio.wait_for(task, 3)

    assert store.lookup_by_session_key(entry.session_key).session_id == expected
    if boundary == "none":
        assert result is not None and result.session_id == expected
    else:
        assert result is None
