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
    CONFIRM_TITLE, Edit, Row, Running, changed_text, confirm_text, decide, explain_text, failed_text,
    newer, replace_waiting, rollback, stored_row, take,
)
from gateway.platforms.event import MessageEvent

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
    """What a stored turn keeps so a later edit can find it and be compared with it."""
    parts = message_digests(event)
    return {"message_parts": parts, "message_author": event.source.user_id} if parts else {}


def _row(message: Dict[str, Any], active: bool) -> Row:
    from agent.context_compressor import user_originated_turn_view
    from agent.message_content import flatten_message_text
    return stored_row(message, active, flatten_message_text(message.get("content")),
                      user_originated_turn_view(message) is not None)


def _read_rows(store: Any, session_id: str) -> Tuple[str, List[Row]]:
    """The conversation's rows, oldest first, with those a summary replaced; rewound rows are gone."""
    session_id = store._follow_reroutes(session_id)
    db = store._db_for_session_id(session_id)
    tip = db.get_compression_tip(session_id) or session_id
    return tip, [
        _row(message, bool(message["active"]) and part == tip)
        for part in db.get_compression_lineage(tip)
        for message in db.get_messages(part, include_inactive=True)
        if message["active"] or message["compacted"]]


class _EditedSession:
    """The session an edit applies to, and the steps ``rollback`` takes in it."""

    def __init__(self, runner: Any, event: MessageEvent, key: str):
        self.runner, self.event, self.key = runner, event, key
        self.adapter, self.store = runner._adapter_for_source(event.source), runner.session_store
        self.state = runner._session_state(key)
        self.guard: Optional[asyncio.Event] = None
        self.turn = self.tip = ""
        self.stopped: List[str] = []

    def running(self) -> Tuple[Optional[Running], str]:
        """The reply in progress and a name for its turn; None and "" when the session is idle."""
        turn, guard = self.state.turn, self.adapter._active_sessions.get(self.key)
        if turn.agent is None and guard is None:
            return None, ""
        event = turn.event or getattr(guard, "event", None)
        tools = bool(getattr(turn.agent, "_current_tool", None))
        if event is None or event.internal:
            return Running(steered=dict(turn.steered_messages), tools=tools), "internal"
        return Running(str(event.message_id or ""), message_digests(event), dict(turn.steered_messages),
                       event.source.user_id or "", tools), str(event.edit_id or event.message_id)

    def replace_queued(self) -> Optional[bool]:
        for waiting in (self.adapter._pending_messages.get(self.key), *self.state.conversation.queued_events):
            replaced = replace_waiting(waiting, self.event) if waiting else None
            if replaced is not None:
                return replaced
        return None

    async def load(self) -> List[Row]:
        self.tip, rows = await asyncio.to_thread(_read_rows, self.store, self.store.peek_session_id(self.key))
        return rows

    async def stop(self) -> bool:
        from gateway.run import _INTERRUPT_REASON_STOP, request_hard_interrupt
        from tools.clarify_gateway import clear_session
        runner, adapter, key = self.runner, self.adapter, self.key
        claim = getattr(adapter, "claim_session", None)
        if claim and not await claim(key) or self.running()[1] not in ("", self.turn):
            return False
        # The guard keeps new messages waiting until the edited one has started.
        task, self.guard = adapter._session_tasks.get(key), asyncio.Event()
        adapter._active_sessions[key] = self.guard
        self.stopped = [*message_digests(self.state.turn.event), *self.state.turn.steered_messages]
        clear_session(key)
        runner._interrupt_running_turn(
            key, interrupt_reason=_INTERRUPT_REASON_STOP, invalidation_reason="message_edited")
        await adapter.cancel_session_processing(key, release_guard=False, discard_pending=False)
        runner._drop_turn_slot(key)
        deadline, interrupted = time.monotonic() + _STOP_SECONDS, []
        while True:
            writing = [worker for worker in self.state.persistent.turn_workers if not worker.finished()]
            if not writing and (task is None or task.done()):
                return True
            if time.monotonic() > deadline:
                return False
            for agent in [worker.agent_holder[0] for worker in writing]:
                if agent is not None and agent not in interrupted:  # it was still being set up until now
                    request_hard_interrupt(agent, _INTERRUPT_REASON_STOP)
                    interrupted.append(agent)
            await asyncio.sleep(0.05)

    async def rewind(self, row_id: int) -> None:
        removed = await asyncio.to_thread(self.store.rewind_session, self.tip, target_row=row_id)
        if removed is None:
            raise RuntimeError(f"session {self.tip} was not rewound to row {row_id}")
        self.store.lookup_by_session_key(self.key).last_prompt_tokens = 0
        self.runner._evict_cached_agent(self.key)
        await self.runner._forget_removed_messages(self.event.source, self.key, [
            message_id for message_id in [*removed["message_ids"], *self.stopped] if message_id != self.event.message_id])

    async def say(self, text: str) -> None:
        source, runner = self.event.source, self.runner
        try:
            await self.adapter.send(source.chat_id, text, metadata=runner._thread_metadata_for_source(
                source, runner._reply_anchor_for_event(self.event)))
        except Exception:
            logger.warning("Could not post about edited message %s", self.event.message_id, exc_info=True)

    async def run(self) -> None:
        self.event.edit_applied = True
        waiting = self.adapter._pending_messages
        if not waiting.get(self.key) and self.state.conversation.queued_events:
            # An empty slot reads as an abandoned queue, whose oldest message would run first.
            waiting[self.key] = self.runner._promote_queued_event(self.key, self.adapter, None)
        self.adapter._start_session_processing(self.event, self.key, interrupt_event=self.guard)

    async def release(self) -> None:
        if self.guard is not None:
            await self.adapter._drain_pending_after_session_command(self.key, self.guard)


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
        from gateway.overlap_restart import admits_local_drain_turn, admits_owned_work, handoff_overlap_event
        if (self._draining and not admits_owned_work(self, source) and not admits_local_drain_turn(self, source)
                and await handoff_overlap_event(self, event, key, require_successor_ready=True)):
            return
        session = _EditedSession(self, event, key)
        edits = session.state.persistent.edits
        async with session.state.persistent.edit_lock:
            confirmed = event._edit_confirmed
            if confirmed is None and not newer(event.edit_id, edits.get(event.message_id, "")):
                return
            edits[event.message_id] = event.edit_id if confirmed is None else edits[event.message_id]
            try:
                await self._apply_message_edit(event, session, confirmed)
            except Exception:
                logger.exception("Could not apply the edit of message %s", event.message_id)
                await session.say(failed_text(False))

    async def _apply_message_edit(self, event: MessageEvent, session: _EditedSession, confirmed: Any) -> None:
        from agent.estop import paused_reply
        key = session.key
        replaced = session.replace_queued()
        if replaced is not None:
            return None if replaced else await session.say(explain_text("merged"))
        entry = self.session_store.lookup_by_session_key(key)
        if entry is None or entry.suspended:
            return None
        rows = await session.load()
        if self.session_store._is_session_ended_in_db(session.tip):
            return None
        edit = Edit(event.message_id, event.source.user_id or "", event.message_parts[0][1], event.text)
        running, session.turn = session.running()
        decision = decide(edit, rows, running)
        if confirmed is not None and (session.state.persistent.edits[event.message_id] != event.edit_id
                                      or confirmed.changed(rows, decision, session.turn)):
            return await session.say(changed_text(False))
        if decision.action == "ignore":
            return None
        if decision.action == "explain":
            return await session.say(explain_text(decision.reason))
        blocked = (paused_reply() or self._active_session_limit_message(key)
                   or (self._external_drain_active and failed_text(False)))
        if blocked:
            return await session.say(blocked)
        seen = confirmed or take(rows, decision, session.turn)
        if decision.action == "rollback" or confirmed is not None:
            await rollback(edit, seen, running, session.turn, session)
            return None

        async def answered(choice: str) -> None:
            if choice == "once":
                event._edit_confirmed = seen
                task = asyncio.create_task(self._run_confirmed_edit(event, session, asyncio.current_task()))
                session.adapter._background_tasks.add(task)
                task.add_done_callback(session.adapter._background_tasks.discard)

        unsent = await self._request_slash_confirm(
            event=event, command="edit", title=CONFIRM_TITLE, handler=answered, include_always=False,
            message=confirm_text(decision.later, decision.tools), user_id=event.source.user_id)
        if unsent:
            await session.say(unsent)

    async def _run_confirmed_edit(self, event: MessageEvent, session: _EditedSession, answering: Any) -> None:
        if answering is session.adapter._session_tasks.get(session.key):
            await asyncio.wait({answering})  # a typed answer holds the session until it is dealt with
        await session.adapter._message_handler(event)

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
