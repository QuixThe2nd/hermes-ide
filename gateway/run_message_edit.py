"""Rolls a session back to a message its author edited, then runs the new text.

``gateway/edit_rollback.py`` decides what an edit does. This module supplies the stored rows and the
reply in progress, and carries out the steps: stop the reply, cut the history, run the message.
"""

import asyncio
import logging
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from gateway.edit_rollback import (
    CONFIRM_TITLE, Decision, Edit, Row, Running, author_of, changed_text, confirm_text, decide, explain_text,
    failed_text, hands_over, newer, refuses, removed, replace_waiting, retried, rollback, stored_row, take, undone,
)
from gateway.platforms.event import MessageEvent
from gateway.run_shutdown import _log_suppressed
from gateway.session_identity import transport_profile_of
from gateway.session_route import runs_elsewhere

logger = logging.getLogger(__name__)

_STOP_SECONDS = 60


class TurnWorker:
    """Whether a turn's thread can still write to the transcript. Cancelling a turn abandons its
    thread without stopping it, and the thread may not even have begun."""

    def __init__(self, agent_holder: List[Any], run: Callable[[], Any]):
        self.agent_holder, self._run, self.task = agent_holder, run, None
        self._lock, self._state = threading.Lock(), "new"

    def __call__(self) -> Any:
        with self._lock:
            if self._state == "done":
                return None
            self._state = "running"
        try:
            return self._run()
        finally:
            self._state = "done"

    def finished(self) -> bool:
        with self._lock:
            if self._state == "new" and self.task.done():
                self._state = "done"
            return self._state == "done"


def message_digests(event: Any) -> Dict[str, str]:
    """The platform messages in an event's text and what each said when it was taken."""
    return {} if event is None or event.internal else {part[0]: part[1] for part in event.message_parts}


def message_metadata(event: Any) -> Dict[str, Any]:
    """What a stored turn keeps so a later edit can find it and be compared with it, and whether a bot sent it."""
    parts = message_digests(event)
    metadata = {"message_parts": parts, "message_author": author_of(event)} if parts else {}
    if event is not None and not event.internal and getattr(event.source, "is_bot", False) is True:
        metadata["from_bot"] = True
    return metadata


def _row(message: Dict[str, Any], active: bool) -> Row:
    from agent.context_compressor import user_originated_turn_view
    from agent.message_content import flatten_message_text
    return stored_row(message, active, flatten_message_text(message.get("content")),
                      user_originated_turn_view(message) is not None)


def _read_rows(store: Any, session_id: str) -> Tuple[str, List[Row]]:
    session_id = store._follow_reroutes(session_id)
    return _rows_in(store._db_for_session_id(session_id), session_id)


def _rows_in(db: Any, session_id: str) -> Tuple[str, List[Row]]:
    """The conversation's rows, oldest first, with those a summary replaced; rewound rows are gone."""
    tip = db.get_compression_tip(session_id) or session_id
    return tip, [
        _row(message, bool(message["active"]) and part == tip)
        for part in db.get_compression_lineage(tip)
        for message in db.get_messages(part, include_inactive=True)
        if message["active"] or message["compacted"] == 1]


async def _restore_records(adapter: Any, records: List[list]) -> None:
    """The rewind failed, so the conversation still holds the messages that were settled for it."""
    try:
        if records:
            await adapter.restore_messages(records)
    except Exception:
        logger.warning("Restart recovery will not run messages that were not removed after all", exc_info=True)


class _EditedSession:
    """The session an edit applies to, and the steps ``rollback`` takes in it."""

    def __init__(self, runner: Any, event: MessageEvent, key: str):
        self.runner, self.event, self.key = runner, event, key
        self.adapter, self.store = runner._adapter_for_source(event.source), runner.session_store
        self.state = runner._session_state(key)
        self.guard: Optional[asyncio.Event] = None
        self.task: Optional[asyncio.Task] = None
        self.turn = self.tip = ""
        self.stopped: List[str] = []
        self.settled: List[list] = []
        self.interrupted = False

    def running(self) -> Tuple[Optional[Running], str]:
        """The reply in progress and a name for its turn; None and "" when the session is idle."""
        turn, guard, event = self.state.turn, self.adapter._active_sessions.get(self.key), self.turn_event()
        if turn.agent is None and guard is None:
            return None, ""
        tools = bool(getattr(turn.agent, "_current_tool", None))
        if event is None or event.internal:
            resumed = event.ledger_message_id if event and self.event.edit_recovered else None
            return Running(str(resumed or ""), steered=dict(turn.steered_messages), tools=tools), "internal"
        return Running(str(event.message_id or ""), message_digests(event), dict(turn.steered_messages),
                       author_of(event), tools), str(event.edit_id or event.message_id or event.timestamp)

    def turn_event(self) -> Optional[MessageEvent]:
        return self.state.turn.event or getattr(self.adapter._active_sessions.get(self.key), "event", None)

    def replying(self) -> bool:
        """Whether only this process can stop the session's reply."""
        return self.state.turn.agent is not None or any(
            not worker.finished() for worker in self.state.persistent.turn_workers)

    def replace_queued(self) -> Optional[bool]:
        """Swap the text where it waits, which can be the queue of the session another chat is routed to."""
        pending, states, receiver = (
            self.adapter._pending_messages, self.runner._sessions_map(), transport_profile_of(self.event.source))
        for lane in dict.fromkeys((self.key, *pending, *states)):
            queued = states[lane].conversation.queued_events if lane in states else ()
            for waiting in (pending.get(lane), *queued):
                if waiting is None or lane != self.key and transport_profile_of(waiting.source) != receiver:
                    continue
                replaced = replace_waiting(waiting, self.event)
                if replaced is not None:
                    return replaced
        return None

    async def load(self) -> List[Row]:
        self.tip, rows = await asyncio.to_thread(_read_rows, self.store, self.store.peek_session_id(self.key))
        return rows

    async def stop(self) -> None:
        from gateway.run import _INTERRUPT_REASON_STOP
        from tools.clarify_gateway import clear_session
        runner, adapter, key = self.runner, self.adapter, self.key
        claim = getattr(adapter, "claim_session", None)
        if claim and not await claim(key):
            raise RuntimeError("another gateway answers this session")
        running, turn = self.running()
        if turn not in ("", self.turn):
            raise RuntimeError("another reply has started")
        clear_session(key)
        self.stopped = [*message_digests(self.state.turn.event), *self.state.turn.steered_messages]
        # The guard keeps new messages waiting until the edited one has started. A gateway that is
        # restarting would send them on to its successor, ahead of the edit, without the mark.
        self.task, self.guard = adapter._session_tasks.get(key), asyncio.Event()
        self.guard.rolling_back = True
        adapter._active_sessions[key], self.interrupted = self.guard, running is not None
        while self.state.turn.next_up:  # taken off the queue by the stopped reply, which will not run it now
            runner._requeue_next(key, adapter, self.state.turn.next_up.pop())
        try:
            runner._interrupt_running_turn(
                key, interrupt_reason=_INTERRUPT_REASON_STOP, invalidation_reason="message_edited")
        finally:
            runner._drop_turn_slot(key)
            try:
                await adapter.cancel_session_processing(key, release_guard=False, discard_pending=False)
            except Exception:
                # Left alone, it would answer the queued messages in a run whose answers are thrown away.
                if adapter._session_tasks.pop(key, None) is not None:
                    self.task.cancel()
                raise
        if not await self._reply_ended(_STOP_SECONDS) and not self.taken():
            raise TimeoutError("the stopped reply can still write to the conversation")

    def taken(self) -> bool:
        """Whether a command has replaced the guard. A guard that is merely gone does not say so: shutting
        down clears them all, and then the edit is still owed to its author."""
        return getattr(self.guard, "taken_over", False)

    async def _reply_ended(self, seconds: float) -> bool:
        """Wait until the stopped reply can no longer write to the conversation, then line up the message
        behind it. False when time runs out or a command such as /stop took the session over."""
        from gateway.run import _INTERRUPT_REASON_STOP, request_hard_interrupt
        deadline, asked = time.monotonic() + seconds, []
        while self.adapter._active_sessions.get(self.key) is self.guard:
            writing = [worker for worker in self.state.persistent.turn_workers if not worker.finished()]
            if not writing and (self.task is None or self.task.done()):
                self.runner._fill_queue_slot(self.key, self.adapter)
                return True
            if time.monotonic() > deadline:
                return False
            for agent in [worker.agent_holder[0] for worker in writing]:
                if agent is not None and agent not in asked:  # it was still being set up until now
                    asked.append(agent)
                    with _log_suppressed(logging.WARNING, "Failed to interrupt a reply in %s: %s", self.key):
                        request_hard_interrupt(agent, _INTERRUPT_REASON_STOP)
            await asyncio.sleep(0.05)
        return False

    async def settle(self, message_ids: List[str]) -> None:
        edited = self.event.message_id
        if settle := getattr(self.adapter, "settle_messages", None):
            self.settled = await settle([i for i in [*message_ids, *self.stopped] if i != edited], edited)

    async def restore(self) -> None:
        await _restore_records(self.adapter, self.settled)

    async def drop(self) -> None:
        if settle := getattr(self.adapter, "settle_messages", None):
            with _log_suppressed(logging.WARNING, "A restart may run the edit of message %s that a command ended: %s",
                                 self.event.message_id):
                await settle([self.event.message_id])

    async def rewind(self, row_id: int) -> None:
        entry = self.store.lookup_by_session_key(self.key)
        self.runner._evict_cached_agent(self.key)
        if await asyncio.to_thread(self.store.rewind_session, self.tip, target_row=row_id) is None:
            raise RuntimeError(f"session {self.tip} was not rewound to row {row_id}")
        entry.last_prompt_tokens = 0
        await self.runner._forget_removed_messages(self.event.source, self.key, None)

    async def say(self, text: str) -> None:
        source, runner = self.event.source, self.runner
        try:
            await self.adapter.send(source.chat_id, text, metadata=runner._thread_metadata_for_source(
                source, runner._reply_anchor_for_event(self.event)))
        except Exception:
            logger.warning("Could not post about edited message %s", self.event.message_id, exc_info=True)

    def run(self) -> None:
        self.event.edit_applied = True
        self.adapter._start_session_processing(self.event, self.key, interrupt_event=self.guard)

    async def run_as_message(self) -> None:
        self.event.edit_applied = True
        await self.adapter.handle_message(self.event)

    async def release(self) -> None:
        if self.guard is not None:
            self.spawn(self._hand_back())

    async def _hand_back(self) -> None:
        if await self._reply_ended(float("inf")):
            await self.adapter._drain_pending_after_session_command(self.key, self.guard)

    def spawn(self, work: Any) -> None:
        task = asyncio.create_task(work)
        self.adapter._background_tasks.add(task)
        task.add_done_callback(self.adapter._background_tasks.discard)


class GatewayMessageEditMixin:
    """Applies the author's edit of a message this gateway has already taken."""

    async def _handle_message_edit(self, event: MessageEvent) -> None:
        source = event.source
        if getattr(self.config, "multiplex_profiles", False):
            self._canonicalize(source)
        if source.profile_route_rejected or not self._is_user_authorized_for_source(source):
            return
        while self._startup_restore_in_progress:
            await asyncio.sleep(0.2)
        key = self._session_key_for_source(source)
        session = _EditedSession(self, event, key)
        edits = session.state.persistent.edits
        async with session.state.persistent.edit_lock:
            if await self._hand_over_edit(event, session):
                return
            confirmed = event._edit_confirmed
            seen = edits.get(event.message_id, "")
            # Recovery repeats the edit it could not get answered; one made since then replaces it.
            if confirmed is None and not newer(event.edit_id, seen) and (
                    not event.edit_recovered or newer(seen, event.edit_id)):
                return
            edits[event.message_id] = event.edit_id if confirmed is None else edits[event.message_id]
            try:
                await self._apply_message_edit(event, session, confirmed)
            except Exception:
                logger.exception("Could not apply the edit of message %s", event.message_id)
                await session.say(failed_text(False))
        # A restart waits for this method, and for the rerun once it has begun or another gateway has it.
        while (session.guard is not None and self._draining and key in session.adapter._active_sessions
               and session.state.turn.agent is None):
            await asyncio.sleep(0.05)

    async def _hand_over_edit(self, event: MessageEvent, session: _EditedSession) -> bool:
        """While this gateway is being replaced: pass the edit on, unless it has to be applied here."""
        from gateway.overlap_restart import admits_local_drain_turn, handoff_overlap_event
        adapter, key = session.adapter, session.key
        while self._draining and not admits_local_drain_turn(self, event.source):
            stopping = self._stop_task is not None  # which drops the guards an edit needs
            if not stopping and not hands_over(True, session.replying(), event._edit_confirmed is not None):
                return False
            if stopping or key not in adapter._active_sessions or adapter._heal_stale_session_lock(key):
                return await handoff_overlap_event(self, event, key, require_successor_ready=True)
            await asyncio.sleep(0.05)  # it is between two turns, or an earlier edit still has it
        return False

    async def _apply_message_edit(self, event: MessageEvent, session: _EditedSession, confirmed: Any) -> None:
        from agent.estop import paused_reply
        from gateway.overlap_restart import expects_successor
        key = session.key
        replaced = session.replace_queued()
        if replaced is not None:
            return None if replaced else await session.say(explain_text("merged"))
        unanswered = event.edit_recovered and not await session.adapter.message_answered(event.message_id)
        edit = Edit(event.message_id, event.source.user_id or "", event.message_parts[0][1], event.text, unanswered)
        entry = self.session_store.lookup_by_session_key(key)
        rows = await session.load() if entry and not entry.suspended else []
        gone = not entry or entry.suspended or self.session_store._is_session_ended_in_db(session.tip)
        if gone and unanswered:
            return await session.run_as_message()
        running, session.turn = session.running()
        decision = Decision("ignore") if gone else decide(edit, rows, running)
        if confirmed is not None and (session.state.persistent.edits[event.message_id] != event.edit_id
                                      or confirmed.changed(rows, decision, session.turn)):
            return await session.say(changed_text(False))
        if decision.action == "ignore":
            if not await self._taken_elsewhere(edit, session, rows, running):
                return None
            decision = Decision("explain", "elsewhere")
        if decision.action == "run":
            return await session.run_as_message()
        if event.edit_recovered and decision.action in ("explain", "confirm"):
            await session.adapter.settle_messages([event.message_id])  # the author is told once, not at every restart
        if decision.action == "explain":
            return await session.say(explain_text(decision.reason))
        blocked = (paused_reply() or self._active_session_limit_message(key)
                   or (self._external_drain_active and failed_text(False))
                   or (refuses(self._draining, expects_successor(self))
                       and self._slash_drain_gate_notice(None, event.source)))
        if blocked:
            return await session.say(blocked)
        seen = confirmed or take(rows, decision, session.turn)
        if decision.action == "rollback" or confirmed is not None:
            await rollback(edit, seen, running, session.turn, session)
            return None

        async def answered(choice: str) -> None:
            if choice == "once":
                event._edit_confirmed = seen
                session.spawn(self._run_confirmed_edit(event, session, asyncio.current_task()))

        unsent = await self._request_slash_confirm(
            event=event, command="edit", title=CONFIRM_TITLE, handler=answered, include_always=False,
            message=confirm_text(decision.later, decision.tools), user_id=event.source.user_id)
        if unsent:
            await session.say(unsent)

    async def _taken_elsewhere(
            self, edit: Edit, session: _EditedSession, rows: List[Row], running: Optional[Running]) -> bool:
        """Whether another session took the message, and the edit would have counted there. A message in a
        thread can go to another chat's session, and where it goes can change before it is edited."""
        source, message_id = session.event.source, edit.message_id
        if not source.thread_id or running and running.holds(message_id) or any(
                row.holds(message_id) or message_id in row.steered for row in rows):
            return False
        receiver = transport_profile_of(source)  # another bot in the thread sees the same message ids
        for lane in self._sessions_map().keys() - {session.key}:
            other = _EditedSession(self, session.event, lane)
            turn = other.turn_event()
            if (turn and transport_profile_of(turn.source) == receiver
                    and decide(edit, [], other.running()[0]).action != "ignore"):
                return True
        db = self.session_store._db_for_key(session.key)

        def stored() -> bool:
            for found in db.sessions_with_platform_message_id(message_id):
                # An earlier session of this same chat took it: the author has left that one behind.
                left_behind = found["session_key"] == session.key and not runs_elsewhere(source)
                if not left_behind and (not receiver or found["transport_profile"] in (None, receiver)):
                    return decide(edit, _rows_in(db, found["id"])[1], None).action != "ignore"
            return False

        return await asyncio.to_thread(stored)

    async def _run_confirmed_edit(self, event: MessageEvent, session: _EditedSession, answering: Any) -> None:
        if answering is session.adapter._session_tasks.get(session.key):
            await asyncio.wait({answering})  # a typed answer holds the session until it is dealt with
        await session.adapter._message_handler(event)

    async def _retried_messages(self, session_id: str) -> Tuple[Dict[str, str], str]:
        """The messages /retry is about to take out and send again, and their author."""
        try:
            return retried((await asyncio.to_thread(_read_rows, self.session_store, session_id))[1])
        except Exception:  # the retry itself is worth more than a later edit of it
            logger.warning("Edits of the message retried in %s will not be found", session_id, exc_info=True)
            return {}, ""

    async def _undo_turns(self, source: Any, session_id: str, turns: int) -> Optional[Dict[str, Any]]:
        """/undo's rewind. Restart recovery hears of it first, as in ``rollback``."""
        adapter, settled = None, []
        try:
            adapter = self._adapter_for_source(source)
            if settle := getattr(adapter, "settle_messages", None):
                rows = (await asyncio.to_thread(_read_rows, self.session_store, session_id))[1]
                settled = await settle(removed(rows, undone(rows, turns)))
        except Exception:
            logger.warning("A crash now may run messages removed from %s again", session_id, exc_info=True)
        try:
            result = await self.async_session_store.rewind_session(session_id, turns)
        except Exception:
            await _restore_records(adapter, settled)
            raise
        if result is None:
            await _restore_records(adapter, settled)
        return result

    def _start_turn_worker(self, session_key: Optional[str], agent_holder: List[Any], run: Callable[[], Any]) -> Any:
        worker = TurnWorker(agent_holder, run)
        worker.task = asyncio.ensure_future(self._run_in_executor_with_context(worker))
        if session_key:
            persistent = self._session_state(session_key).persistent
            persistent.turn_workers = [w for w in persistent.turn_workers if not w.finished()] + [worker]
        return worker.task

    async def _forget_removed_messages(self, source: Any, key: str, message_ids: Optional[List[str]]) -> None:
        """Keep restart recovery from running messages a rewind took out of the conversation."""
        try:
            await self.async_session_store.clear_resume_pending(key)
            settle = getattr(self._adapter_for_source(source), "settle_messages", None)
            if settle and message_ids:
                await settle(message_ids)
        except Exception:
            logger.warning("A restart may run messages removed from %s again", key, exc_info=True)
