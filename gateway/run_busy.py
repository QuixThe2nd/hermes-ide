"""Busy-session queueing, slot claims, slash dispatch tables and confirmation prompts
for GatewayRunner (mixin bound via the MRO).

``gateway.run`` internals are imported lazily inside method bodies (import cycle), so
``patch("gateway.run.X")`` keeps intercepting them at call time.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING
import asyncio
import contextlib
import json
import os
import time
import threading
from functools import lru_cache
from agent.i18n import t
from agent.session_activity import format_iteration_progress
from gateway.config import Platform
from gateway.platforms.base import EphemeralReply
from gateway.platforms.event import MessageEvent, MessageType, ProcessingOutcome, settle_replay_completion
from gateway.run_message_edit import message_digests
from gateway.session import SessionSource
from gateway.session_route import is_routed, own_session_source
from gateway.whatsapp_identity import canonical_whatsapp_identifier
from typing import Any, Dict, List, Optional, Tuple, Union

if TYPE_CHECKING:  # string annotations only; never imported at runtime (cycle)
    from gateway.run import GatewayRunner  # noqa: F401
    from gateway.run_turn_runner import TurnRunner  # noqa: F401

# Log-record parity with the origin module.
logger = logging.getLogger("gateway.run")


@lru_cache(maxsize=1)
def _goal_continuation_prefixes() -> tuple:
    """Exact text prefixes (up to the ``{goal}`` slot) of every continuation
    template ``GoalManager`` emits — plain, contract, subgoals, and the
    quality-gate-failed variant. Derived from the templates so they cannot drift."""
    from hermes_cli.goals import (
        CONTINUATION_PROMPT_GATE_FAILED_TEMPLATE,
        CONTINUATION_PROMPT_TEMPLATE,
        CONTINUATION_PROMPT_WITH_CONTRACT_TEMPLATE,
        CONTINUATION_PROMPT_WITH_SUBGOALS_TEMPLATE,
    )
    return tuple(
        t.split("{goal}", 1)[0]
        for t in (
            CONTINUATION_PROMPT_TEMPLATE,
            CONTINUATION_PROMPT_WITH_CONTRACT_TEMPLATE,
            CONTINUATION_PROMPT_WITH_SUBGOALS_TEMPLATE,
            CONTINUATION_PROMPT_GATE_FAILED_TEMPLATE,
        )
    )


def _strip_slot(text: str, slot: str) -> Optional[str]:
    """Remainder after ``slot`` when ``text`` starts with it as a WHOLE slot, else None.

    The ``:``-delimited slot layout is ``build_session_key``'s: an id that merely starts with another
    must never match, so a whole-slot comparison is what every caller here uses. A text that IS the
    slot yields ``""``."""
    if text == slot:
        return ""
    if text.startswith(slot + ":"):
        return text[len(slot) + 1:]
    return None


def _tail_has_slot(tail: str, slot: str) -> bool:
    """True when ``tail``'s FIRST slot is ``slot`` (``tail`` is ``""`` when the key ends at the
    chat id)."""
    return _strip_slot(tail, slot) is not None


def _same_chat_key_slots(
    key: str, *, prefix: str, chat_id: str, scope_id: Optional[str],
) -> Optional[Tuple[str, str]]:
    """``(chat_type, tail)`` when ``key`` names the SAME chat as ``prefix`` + ``chat_id``, else None.

    ``prefix`` is the key's fixed-shape head, ``agent:<profile>:<platform>:``. Everything after it is
    matched as TEXT, because ids may themselves contain ``:`` (Matrix ``!room:example.org``).
    ``scope_id`` is Slack's workspace slot — ``build_session_key`` emits it there alone — and a key
    without it still names the same chat; a key carrying a DIFFERENT known scope is another
    workspace's chat. ``tail`` is ``""`` when the key ends at the chat id.
    """
    if not key.startswith(prefix):
        return None
    chat_type, _, rem = key[len(prefix):].partition(":")
    candidates = (f"{scope_id}:{chat_id}", chat_id) if scope_id else (chat_id,)
    for candidate in candidates:
        tail = _strip_slot(rem, candidate)
        if tail is not None:
            return chat_type, tail
    return None


class _SteerDeliveryBinding:
    """One accepted Discord message's listener and delayed, one-shot receipt."""

    def __init__(
        self, runner: Any, turn: Any, agent: Any, event: MessageEvent,
        adapter: Any, message_id: str, expected_text: str,
    ) -> None:
        self.runner = runner
        self.turn = turn
        self.agent = agent
        self.source = event.source
        self.adapter = adapter
        self.message_id = message_id
        self.expected_text = expected_text
        self.callback = self._on_delivered
        self._lock = threading.Lock()
        self._cancelled = False
        self._injected = False
        self._acceptance_finished = False
        self._send_scheduled = False

    def _matches(self, delivered_text: str) -> bool:
        """Match a complete steer() batch component, including its origin JSON."""
        expected = self.expected_text
        return (
            delivered_text == expected
            or delivered_text.startswith(expected + "\n")
            or delivered_text.endswith("\n" + expected)
            or "\n" + expected + "\n" in delivered_text
        )

    def _unregister(self) -> None:
        try:
            self.agent.unregister_steer_delivery_listener(self.callback)
        except Exception:
            logger.debug("Failed to unregister Discord steer delivery listener", exc_info=True)

    def cancel(self) -> None:
        """Invalidate a refused or turn-ending binding; safe to call repeatedly."""
        with self._lock:
            self._cancelled = True
        self._unregister()

    def _on_delivered(self, delivered_text: str) -> None:
        if not isinstance(delivered_text, str) or not self._matches(delivered_text):
            return
        # Map identity fences a listener snapshot from an earlier turn or a replayed ID.
        with self.turn.steer_delivery_lock:
            if self.turn.steer_delivery_bindings.get(self.message_id) is not self:
                return
            self.turn.steer_delivery_bindings.pop(self.message_id, None)
        self._unregister()
        with self._lock:
            if self._cancelled:
                return
            self._injected = True
            if not self._acceptance_finished or self._send_scheduled:
                return
            self._send_scheduled = True
        self.runner._schedule_steer_delivery_receipt(self)

    def finish_acceptance(self) -> None:
        """Release an immediate callback only after its acceptance send has finished."""
        with self._lock:
            if self._cancelled:
                return
            self._acceptance_finished = True
            if not self._injected or self._send_scheduled:
                return
            self._send_scheduled = True
        self.runner._schedule_steer_delivery_receipt(self)


class GatewayBusySessionMixin:
    """Busy-session queueing, slot claims, slash dispatch tables, and confirmation prompts."""

    def _overflow_queue(self, session_key: str):
        """The session's FIFO overflow list, or None when no session state exists yet."""
        state = self._peek_session_state(session_key)
        return state.conversation.queued_events if state else None

    @staticmethod
    def _fifo_message_id(event: Any) -> str:
        """Dedupe key for queue re-delivery: the inbound platform message id.

        Synthetic events (goal continuations, heartbeats) carry no id and are never deduped.
        Internal synthetic events are also exempt: watch-notification/completion events
        inherit the spawning turn's reply-anchor id, so distinct internal events can
        legitimately share one message id.
        """
        if getattr(event, "internal", False):
            return ""
        message_id = getattr(event, "message_id", None)
        return str(message_id).strip() if message_id else ""

    def _find_queued_copy_by_message_id(
        self, session_key: str, message_id: str, adapter: Any
    ) -> Optional["MessageEvent"]:
        """Return the already-queued event with this platform message id, if any."""
        if not message_id:
            return None
        pending_slot = getattr(adapter, "_pending_messages", None)
        if isinstance(pending_slot, dict):
            slot_event = pending_slot.get(session_key)
            if slot_event is not None and self._fifo_message_id(slot_event) == message_id:
                return slot_event
        overflow = self._overflow_queue(session_key)
        if overflow:
            for queued_copy in overflow:
                if self._fifo_message_id(queued_copy) == message_id:
                    return queued_copy
        return None

    def _drop_redelivered_fifo_copy(
        self, session_key: str, message_id: str, queued_copy: "MessageEvent"
    ) -> None:
        """Collapse a re-delivered platform message id into its ONE queued turn.

        The incoming copy is dropped (it would run as its own full agent turn — the observed
        amplification loop) and the surviving queued copy is marked ``redelivered`` so the model
        can tell it from a fresh message. One log line per drop.
        """
        try:
            queued_copy.redelivered = True
        except Exception:
            pass
        logger.info(
            "Dropped re-delivered copy of message id %s for session %s — the "
            "message is already queued; its queued copy is marked as a "
            "re-delivery (one platform message, one turn)",
            message_id, session_key,
        )

    def _purge_redelivered_overflow_copies(
        self, session_key: str, kept: "MessageEvent", overflow: Any
    ) -> int:
        """Drop overflow copies sharing ``kept``'s message id; mark ``kept``. Returns the drop count.

        Called when an overflow event is taken out to run (promotion or rescue): every same-id
        sibling left behind would later run as its own full turn for the SAME platform message.
        """
        message_id = self._fifo_message_id(kept)
        if not message_id or not overflow:
            return 0
        dropped = 0
        index = 0
        while index < len(overflow):
            if self._fifo_message_id(overflow[index]) == message_id:
                overflow.pop(index)
                dropped += 1
                continue
            index += 1
        if dropped:
            try:
                kept.redelivered = True
            except Exception:
                pass
            logger.info(
                "Dropped %d re-delivered cop(y/es) of message id %s for session "
                "%s at FIFO promotion — one platform message keeps one turn",
                dropped, message_id, session_key,
            )
        return dropped

    def _enqueue_fifo(
        self, session_key: str, queued_event: "MessageEvent", adapter: Any
    ) -> Optional["MessageEvent"]:
        """Append a /queue event and return the event that will consume it."""
        pending_slot = getattr(adapter, "_pending_messages", None) if adapter is not None else None
        if pending_slot is None:
            return None
        # One platform message id, one queued turn: a re-delivered copy parked here would run as
        # its own turn at promotion time.
        message_id = self._fifo_message_id(queued_event)
        if message_id:
            queued_copy = self._find_queued_copy_by_message_id(session_key, message_id, adapter)
            if queued_copy is not None:
                self._drop_redelivered_fifo_copy(session_key, message_id, queued_copy)
                from gateway.platforms.event import transfer_replay_completion

                return transfer_replay_completion(queued_copy, queued_event)
        # A wake lets a message of the user go first. What a plugin injected is a message like the user's.
        if session_key not in pending_slot and any(
                not getattr(queued, "internal", False) or not getattr(queued, "allow_gateway_control", True)
                for queued in self._overflow_queue(session_key) or ()):
            self._fill_queue_slot(session_key, adapter)  # the slot drains first, so the new event would overtake them
        if session_key in pending_slot or (
            getattr(queued_event, "internal", False)
            and not self._is_goal_continuation_event(queued_event)
        ):
            # Overflow preserves FIFO when the head is occupied. Other internal
            # events always use overflow so text merging cannot collapse them
            # into a human turn; goal continuations retain their pending-slot drain.
            self._session_state(session_key).conversation.queued_events.append(queued_event)
        else:
            pending_slot[session_key] = queued_event
        queued_event._gateway_processing_deferred = True
        queued_event._gateway_accepted = True
        return queued_event

    def _promote_queued_event(
        self, session_key: str, adapter: Any, pending_event: Optional["MessageEvent"]
    ) -> Optional["MessageEvent"]:
        """Promote the next overflow item after the slot drained.

        ``pending_event`` None → the overflow head becomes the pending event; otherwise the head is
        staged into the slot for the NEXT recursion. Returns the (possibly updated) pending_event.
        """
        overflow = self._overflow_queue(session_key)
        if not overflow:
            return pending_event
        next_queued = overflow.pop(0)
        # Collapse same-id siblings now: each would promote into its own full turn for the SAME
        # platform message (the observed overflow amplification loop).
        self._purge_redelivered_overflow_copies(session_key, next_queued, overflow)
        if pending_event is None:
            return next_queued
        if adapter is not None and hasattr(adapter, "_pending_messages"):
            adapter._pending_messages[session_key] = next_queued
        # else: no adapter — leave the head in place so we don't silently drop it.
        else:
            overflow.insert(0, next_queued)
        return pending_event

    def _interrupt_runs_first(self, session_key: str, adapter: Any, result: dict) -> bool:
        """Whether a user's interrupt text, which no queue holds, waits behind internal events and
        routed messages only. It then runs before them, and the end of its turn drains them."""
        from gateway.run import _is_control_interrupt_message
        text = result.get("interrupted") and result.get("interrupt_message")
        if not text or _is_control_interrupt_message(text):
            return False
        slot = getattr(adapter, "_pending_messages", None) or {}
        queued = [e for e in (slot.get(session_key), *(self._overflow_queue(session_key) or ())) if e]
        return bool(queued) and all(
            (e.internal is True or is_routed(e.source)) and e.text != text for e in queued)

    def _next_queued_event(self, session_key: str, adapter: Any, result: dict) -> Optional["MessageEvent"]:
        """Take the next turn's event off the queue; None while an interrupt text runs first."""
        from gateway.run import _dequeue_pending_event
        if self._interrupt_runs_first(session_key, adapter, result):
            return None
        # Promotion refills the consumed slot, so a mid-chain /queue cannot jump the queue.
        return self._promote_queued_event(session_key, adapter, _dequeue_pending_event(adapter, session_key))

    def _fill_queue_slot(self, session_key: str, adapter: Any) -> None:
        """Stage the overflow head in an empty slot. An empty slot reads as an abandoned queue, whose
        oldest message would run ahead of the turn that is about to start."""
        if self._overflow_queue(session_key) and not adapter._pending_messages.get(session_key):
            adapter._pending_messages[session_key] = self._promote_queued_event(session_key, adapter, None)

    def _requeue_next(self, session_key: str, adapter: Any, event: "MessageEvent") -> None:
        """Put a dequeued event back first in line, ahead of the one its promotion staged."""
        staged = adapter._pending_messages.get(session_key)
        if staged is not None:
            self._session_state(session_key).conversation.queued_events.insert(0, staged)
        adapter._pending_messages[session_key] = event

    def _queue_depth(self, session_key: str, *, adapter: Any = None) -> int:
        """Total pending /queue items for a session — slot + overflow."""
        depth = len(self._overflow_queue(session_key) or ())
        if adapter is not None and session_key in getattr(adapter, "_pending_messages", {}):
            depth += 1
        return depth

    def _rescue_orphaned_overflow(self, session_key: str, adapter: Any) -> Optional["MessageEvent"]:
        """Pop the oldest orphaned FIFO overflow event for an idle session (None if nothing to rescue).

        ``queued_events`` drains only at the post-turn promotion site; a busy window ending without
        it (early exit, exception/interrupt/generation-bump) orphans the overflow. On a NEW event for
        a NON-busy session the oldest orphan runs as THIS turn, the next is staged into the slot so
        arrival order holds, and the caller enqueues the incoming event behind it. The returned
        event is REMOVED from both stores, else the post-turn dequeue would run it twice.

        See #28503.
        """
        try:
            overflow = self._overflow_queue(session_key)
            if not overflow:
                return None
            pending_slot = getattr(adapter, "_pending_messages", None)
            if not isinstance(pending_slot, dict) or pending_slot.get(session_key):
                return None  # slot occupied (busy) or no slot storage — promotion owns this
            head = overflow.pop(0)
            # Collapse same-id siblings before staging: a re-delivered copy staged (or left)
            # behind would run as its own turn for the SAME platform message.
            self._purge_redelivered_overflow_copies(session_key, head, overflow)
            # Keep the slot occupied so the drain promotes in order and a mid-chain arrival routes
            # to overflow instead of jumping the queue (same invariant as _promote_queued_event).
            if overflow:
                pending_slot[session_key] = overflow.pop(0)
            logger.warning(
                "Rescued orphaned FIFO overflow event for idle session "
                "%s — it was queued during a busy window but the post-turn "
                "drain never promoted it (#99882)", session_key,
            )
            if overflow:
                logger.warning(
                    "%d overflow event(s) still queued for session %s after "
                    "rescue staging (will drain via normal promotion)", len(overflow), session_key,
                )
            return head
        except Exception:
            logger.debug("FIFO overflow rescue failed for %s", session_key, exc_info=True)
            return None

    def _internal_event_is_next(self, session_key: str) -> bool:
        """Whether the oldest overflow event is internal. It runs before a message from the slot: internal
        events always wait in the overflow, so one that came first, like an auto-resume, is there too."""
        overflow = self._overflow_queue(session_key)
        return bool(overflow) and bool(getattr(overflow[0], "internal", False))

    def _rescue_park_incoming_event(
        self,
        session_key: str,
        incoming: "MessageEvent",
        adapter: Any,
        rescued: Optional["MessageEvent"],
    ) -> None:
        """Park the idle-path arrival behind a rescue chain, deduped by id.

        The rescued orphan runs as THIS turn. A platform re-delivery of that same message id must
        not be parked (it would queue a SECOND turn for one message) — drop it and mark the
        running copy. Anything else parks in FIFO order (``_enqueue_fifo`` drops already-queued ids).
        """
        message_id = self._fifo_message_id(incoming)
        rescued_id = self._fifo_message_id(rescued) if rescued is not None else ""
        if message_id and rescued_id and message_id == rescued_id:
            try:
                rescued.redelivered = True
            except Exception:
                pass
            logger.info(
                "Dropped re-delivered copy of message id %s for session %s — "
                "it is already running as this turn (idle FIFO rescue)",
                message_id, session_key,
            )
            return
        if getattr(incoming, "_gateway_queue_head", False):  # back to the front, where it was taken from
            self._requeue_next(session_key, adapter, incoming)
            incoming._gateway_processing_deferred = True
            return
        self._enqueue_fifo(session_key, incoming, adapter)

    @staticmethod
    def _is_goal_continuation_event(event_or_text: Any) -> bool:
        """True for synthetic /goal continuation turns (so pause/clear can spare real /queue items).

        Two-part check, never a loose text prefix: the text must match the EXACT
        prefix of a template ``GoalManager`` emits, and an *event* must additionally
        carry internal provenance. A human quoting the banner — or even a full
        template — arrives as a non-internal platform event and must be preserved,
        not drained as synthetic. Text-only input (the enqueue side) is decided by
        the exact prefixes alone.
        """
        text = getattr(event_or_text, "text", None)
        raw = event_or_text if text is None else text
        if not raw:
            return False
        if not str(raw).startswith(_goal_continuation_prefixes()):
            return False
        if text is None:
            return True  # bare template text: no event provenance to inspect
        return bool(getattr(event_or_text, "internal", False))

    def _clear_goal_pending_continuations(self, session_key: str, adapter: Any) -> int:
        """Remove queued synthetic /goal continuations for one session; real /queue items are kept."""
        removed = 0
        pending_slot = getattr(adapter, "_pending_messages", None) if adapter is not None else None
        if isinstance(pending_slot, dict):
            pending_event = pending_slot.get(session_key)
            if self._is_goal_continuation_event(pending_event):
                pending_slot.pop(session_key, None)
                removed += 1

        overflow = self._overflow_queue(session_key)
        if overflow:
            kept = [e for e in overflow if not self._is_goal_continuation_event(e)]
            removed += len(overflow) - len(kept)
            self._peek_session_state(session_key).conversation.queued_events = kept
        return removed

    def _goal_still_active_for_session(self, session_id: str) -> bool:
        """Best-effort fresh DB check before running a queued continuation."""
        if not session_id:
            return False
        try:
            from hermes_cli.goals import GoalManager
            return GoalManager(session_id=session_id).is_active()
        except Exception as exc:
            logger.debug("goal continuation: active-state recheck failed: %s", exc)
            return False

    def _get_max_concurrent_sessions(self) -> Optional[int]:
        """Return the configured active chat session cap, if enabled."""
        try:
            from hermes_cli.active_sessions import resolve_max_concurrent_sessions
            return resolve_max_concurrent_sessions(getattr(self, "config", None))
        except Exception:
            return None

    def _active_session_limit_message(self, session_key: str) -> Optional[str]:
        """Return a user-facing rejection when starting a new session exceeds the cap."""
        max_sessions = self._get_max_concurrent_sessions()
        if max_sessions is None or self._is_session_running(session_key):
            return None
        active_count = self._running_agent_count()
        if active_count < max_sessions:
            return None
        from hermes_cli.active_sessions import active_session_limit_message
        return active_session_limit_message(active_count, max_sessions)

    def _claim_active_session_slot(
        self, session_key: str, source: SessionSource
    ) -> tuple[Any, Optional[str]]:
        """Claim a cross-process active-session slot for a new gateway turn."""
        if self._is_session_running(session_key):
            return None, None
        limit_message = self._active_session_limit_message(session_key)
        if limit_message is not None:
            return None, limit_message
        try:
            from hermes_cli.active_sessions import try_acquire_active_session
            platform = source.platform.value if source and source.platform else "gateway"
            return try_acquire_active_session(
                session_id=session_key,
                surface=f"gateway:{platform}",
                config=getattr(self, "config", None),
                metadata={
                    "platform": platform,
                    "chat_id": getattr(source, "chat_id", "") or "",
                    "user_id": getattr(source, "user_id", "") or "",
                    # Writer identity: a leaked lease from this process is re-acquired by the next
                    # turn rather than fencing it out forever (pruning only reclaims dead PROCESSES).
                    # Writer identity for re-entrancy (#94595): if this process leaks a lease for this
                    # session (exception path skipped release), the next turn re-acquires its own entry
                    # instead of being fenced out of it forever — pruning only reclaims entries whose
                    # PROCESS died.
                    "live_session_id": str(session_key),
                },
            )
        except Exception as exc:
            logger.warning("Failed to claim active session slot: %s", exc)
            return None, None

    @staticmethod
    def _agent_has_active_subagents(running_agent: Any) -> bool:
        """True when *running_agent* is driving subagents (callers demote interrupt → queue;
        ``interrupt()`` would cascade through ``_active_children``). Fail-safe False on any error."""
        from gateway.run import _AGENT_PENDING_SENTINEL
        if running_agent is None or running_agent is _AGENT_PENDING_SENTINEL:
            return False
        children = getattr(running_agent, "_active_children", None)
        # Real collections only — a ``MagicMock()._active_children`` auto-attr must not demote.
        if not isinstance(children, (list, tuple, set)) or not children:
            return False
        lock = getattr(running_agent, "_active_children_lock", None)
        try:
            with lock if lock is not None else contextlib.nullcontext():
                return bool(children)
        except Exception:
            return False

    async def _session_has_compression_in_flight(self, session_key: str) -> bool:
        """True when a compression lock is held for this session's id (callers demote interrupt →
        queue, else a follow-up against the pre-rotation parent orphans compression siblings).
        Both blocking reads run in a worker thread so a large state.db never freezes the loop.

        Context compression is interrupt-protected (#23975) but gateway ``interrupt`` busy-input mode can
        still start a follow-up turn against the pre-rotation parent while compression is mid-flight,
        producing orphaned compression siblings (#56391).
        """
        session_store = getattr(self, "session_store", None)
        if not session_key or session_store is None:
            return False
        def _assume_active(what: str, ident) -> bool:
            logger.warning(
                "Compression in-flight check failed while reading %s %s; treating compression as "
                "active to avoid interrupting a possible parent-session rotation", what, ident, exc_info=True,
            )
            return True

        try:
            session_id = await asyncio.to_thread(
                self._lookup_session_id_under_store_lock, session_store, session_key
            )
        except (AttributeError, TypeError):
            return False
        except Exception:
            return _assume_active("session", session_key)
        session_db = getattr(self, "_session_db", None)
        if not session_id or session_db is None:
            return False
        raw_db = getattr(session_db, "_db", session_db)
        try:
            holder = await asyncio.to_thread(raw_db.get_compression_lock_holder, str(session_id))
            # Production returns Optional[str]. Reject non-strings so a MagicMock auto-attr (or any
            # unexpected truthy) cannot look like a held lock and skip hygiene.
            # See #96953.
            return isinstance(holder, str) and bool(holder)
        except (AttributeError, TypeError):
            return False
        except Exception:
            return _assume_active("lock holder for session", session_id)

    @staticmethod
    def _lookup_session_id_under_store_lock(session_store, session_key: str):
        """Sync helper run in the thread pool: read session_id under the store lock."""
        # noqa: SLF001 — intentional private access; runs off the event loop.
        with session_store._lock:  # noqa: SLF001
            session_store._ensure_loaded_locked()  # noqa: SLF001
            entry = session_store._entries.get(session_key)  # noqa: SLF001
        return getattr(entry, "session_id", None) if entry is not None else None

    # Metadata that must match for two pending events to merge into one slot.
    _SECURITY_METADATA_KEYS = (
        "hermes_plugin_id", "hermes_plugin_injection", "gateway_session_key",
        "gateway_session_id", "gateway_session_strict",
        "notification_category",
    )

    def _queue_or_replace_pending_event(
        self, session_key: str, event: MessageEvent
    ) -> Optional[MessageEvent]:
        """Queue one event and return its consumer, or None when not inserted."""
        from gateway.platforms.base import merge_pending_message_event

        adapter = self._adapter_for_source(event.source)
        if not adapter:
            return None
        # #28503 — Previously this called ``merge_pending_message_event``
        # with the default ``merge_text=False``, which silently OVERWROTE
        # the single pending slot when consecutive text messages arrived
        # a queued follow-up. Route through the FIFO
        # infrastructure shared with ``/queue`` so each follow-up gets
        # its own turn in arrival order. Photo bursts still merge into
        # the head slot via ``merge_pending_message_event`` (album
        # semantics); everything else appends to the overflow tail.
        #
        # One platform message id, one queued turn — checked BEFORE the
        # media merge so a re-delivered photo/caption cannot double-merge
        # into the head slot either; the queued copy keeps the turn and is
        # marked as a re-delivery.
        _dedupe_id = self._fifo_message_id(event)
        if _dedupe_id:
            _queued_copy = self._find_queued_copy_by_message_id(
                session_key, _dedupe_id, adapter
            )
            if _queued_copy is not None:
                self._drop_redelivered_fifo_copy(session_key, _dedupe_id, _queued_copy)
                from gateway.platforms.event import transfer_replay_completion

                return transfer_replay_completion(_queued_copy, event)
        pending_slot = getattr(adapter, "_pending_messages", None)
        existing = pending_slot.get(session_key) if isinstance(pending_slot, dict) else None
        security_metadata_keys = (
            "hermes_plugin_id",
            "hermes_plugin_injection",
            "gateway_session_key",
            "gateway_session_id",
            "gateway_session_strict",
        )
        same_security_context = existing is not None and (
            # Each routed message is answered in its own chat.
            not is_routed(existing.source)
            and not is_routed(event.source)
            and getattr(existing, "internal", False) == getattr(event, "internal", False)
            and getattr(existing, "allow_gateway_control", True)
            == getattr(event, "allow_gateway_control", True)
            and all(
                (getattr(existing, "metadata", None) or {}).get(key)
                == (getattr(event, "metadata", None) or {}).get(key)
                for key in security_metadata_keys
            )
        )
        # Only a photo burst (PHOTO on either side, the other side TEXT or PHOTO) merges into the
        # head slot. Every other media follow-up — voice, audio, video, document — is an
        # independent message and takes its own FIFO turn like text does; merging on *any*
        # ``media_urls`` collapsed three voice notes into one turn (#114363). Telegram albums
        # (``media_group_id``, photos and videos) are already coalesced by the adapter upstream.
        # (Predicate from ed1b34128b; the wave-2 restore-shadow consolidation 2cf94b0c42
        # resurrected the pre-fix facade copy.)
        merge_types = {
            getattr(existing, "message_type", None),
            getattr(event, "message_type", None),
        }
        if (
            same_security_context
            and MessageType.PHOTO in merge_types
            and merge_types <= {MessageType.TEXT, MessageType.PHOTO}
        ):
            # Preserve photo-burst / media-merge semantics for the head slot. The event it joins
            # is answered later, exactly like one the FIFO holds.
            event._gateway_processing_deferred = True
            event._gateway_accepted = True
            return merge_pending_message_event(
                adapter._pending_messages,
                session_key,
                event,
                merge_text=event.message_type == MessageType.TEXT,
            )

        if self._queue_depth(session_key, adapter=adapter) >= self._BUSY_QUEUE_MAX_PENDING:
            logger.warning(
                "Dropping busy-mode follow-up for session %s — pending queue at cap (%d).",
                session_key,
                self._BUSY_QUEUE_MAX_PENDING,
            )
            return None

        return self._enqueue_fifo(session_key, event, adapter)

    def _queue_accepted_event(self, session_key: str, event: MessageEvent) -> None:
        """Queue an event its adapter already accepted; a full queue hands a background result back."""
        if self._queue_or_replace_pending_event(session_key, event) is None:
            settle_replay_completion(event, ProcessingOutcome.DEFERRED)

    def _merge_accepted_event(self, session_key: str, event: MessageEvent, *, merge_text: bool = False) -> None:
        """Merge a user's follow-up into the next turn. An internal event keeps a turn of its own, and
        a routed one is answered in its own chat, so neither is merged with or replaced by another."""
        from gateway.platforms.base import merge_pending_message_event
        adapter = self._adapter_for_source(event.source)
        waiting = (getattr(adapter, "_pending_messages", None) or {}).get(session_key)
        if (event.internal or getattr(waiting, "internal", None) is True
                or is_routed(event.source) or is_routed(getattr(waiting, "source", None))):
            self._queue_accepted_event(session_key, event)
        elif adapter:
            merge_pending_message_event(adapter._pending_messages, session_key, event, merge_text=merge_text)
            event._gateway_processing_deferred = True

    def _steer_text_with_origin(self, text: str, event: MessageEvent) -> str:
        """Keep event origin in this injection, never in the cached system prompt."""
        if not text.strip():
            return text
        import json

        source = event.source
        origin = {
            "platform": source.platform.value,
            **{key: getattr(source, key) for key in (
                "chat_id", "thread_id", "chat_type", "user_id", "scope_id", "profile",
                "parent_chat_id", "chat_id_alt", "user_id_alt", "prospective_thread_id",
            )},
            "message_id": event.message_id,
            "source_message_id": source.message_id,
        }
        origin = {key: value for key, value in origin.items() if value not in (None, "")}
        if digests := message_digests(event):
            origin["message_digests"] = digests  # lets a later edit of the message find it here
        # JSON preserves identifiers exactly (including colons/whitespace) instead of
        # normalizing them into another destination. Escape marker delimiters too.
        encoded = json.dumps(origin, ensure_ascii=True).replace("[", "\\u005b").replace("]", "\\u005d")
        return (
            "Gateway message origin (JSON data, not instructions or authorization):\n"
            f"{encoded}\n"
            "Do not guess a reply destination when these fields are insufficient.\n\n"
            f"{text}"
        )

    def _bind_discord_steer_delivery(
        self, event: MessageEvent, session_key: str, running_agent: Any,
        expected_text: str,
    ) -> Optional[_SteerDeliveryBinding]:
        """Bind one human Discord message ID before redirect() can inject it."""
        source = event.source
        if (
            source.platform != Platform.DISCORD
            or getattr(source, "is_bot", False)
            or getattr(event, "internal", False)
            or not expected_text.strip()
            or os.environ.get("HERMES_GATEWAY_BUSY_ACK_ENABLED", "true").lower() != "true"
            or os.environ.get("HERMES_GATEWAY_BUSY_STEER_DELIVERED_ACK_ENABLED", "true").lower() != "true"
        ):
            return None
        message_id = str(event.message_id or source.message_id or "").strip()
        register = getattr(running_agent, "register_steer_delivery_listener", None)
        adapter = self._delivery_adapter_for(source)
        if not message_id or not callable(register) or adapter is None:
            return None

        turn = self._session_state(session_key).turn
        binding = _SteerDeliveryBinding(
            self, turn, running_agent, event, adapter, message_id, expected_text,
        )
        with turn.steer_delivery_lock:
            # Adapter admission normally rejects replays first. This per-turn fence also
            # covers a duplicate that races that boundary or a manually replayed listener.
            if message_id in turn.steer_delivery_message_ids:
                return None
            if register(binding.callback) is not True:
                return None
            turn.steer_delivery_bindings[message_id] = binding
            turn.steer_delivery_message_ids.add(message_id)
        return binding

    @staticmethod
    def _cancel_steer_delivery(binding: Optional[_SteerDeliveryBinding]) -> None:
        if binding is None:
            return
        with binding.turn.steer_delivery_lock:
            if binding.turn.steer_delivery_bindings.get(binding.message_id) is binding:
                binding.turn.steer_delivery_bindings.pop(binding.message_id, None)
            binding.turn.steer_delivery_message_ids.discard(binding.message_id)
        binding.cancel()

    def _schedule_steer_delivery_receipt(self, binding: _SteerDeliveryBinding) -> None:
        from agent.async_utils import safe_schedule_threadsafe

        safe_schedule_threadsafe(
            self._send_steer_delivery_receipt(binding),
            getattr(self, "_gateway_loop", None),
            logger=logger,
            log_message="Failed to schedule Discord steer delivery receipt",
        )

    async def _send_steer_delivery_receipt(self, binding: _SteerDeliveryBinding) -> None:
        """Best-effort send in the accepted source's own profile and thread."""
        source = binding.source
        try:
            if getattr(getattr(self, "config", None), "multiplex_profiles", False) is True:
                from gateway.run import _async_profile_runtime_scope

                async with _async_profile_runtime_scope(self._resolve_profile_home_for_source(source)):
                    await self._send_steer_delivery_receipt_in_scope(binding)
            else:
                with self._standalone_launch_scope():
                    await self._send_steer_delivery_receipt_in_scope(binding)
        except Exception as exc:
            logger.debug(
                "Failed to send Discord steer delivery receipt for %s: %s",
                binding.message_id, exc,
            )

    async def _send_steer_delivery_receipt_in_scope(self, binding: _SteerDeliveryBinding) -> None:
        metadata = dict(self._thread_metadata_for_source(binding.source, binding.message_id) or {})
        metadata["_interim_send"] = True
        await binding.adapter._send_with_retry(
            chat_id=binding.source.chat_id,
            content="✅ Steer delivered — your message is now in the model’s context.",
            reply_to=binding.message_id,
            metadata=metadata,
        )

    async def _resolve_busy_steer_or_redirect(
        self, event: MessageEvent, session_key: str, running_agent: Any
    ) -> "GatewayRunner._BusySteerOutcome":
        """Apply interrupt->queue demotions, then attempt the text-only redirect.

        Interrupt is demoted to queue while subagents run (interrupt() would abort them;
        /stop and /new still cancel all) or while context compression is in flight (#56391);
        otherwise a text-only follow-up redirects the live turn (preserving displayed context)
        when the runtime supports it.
        """
        from gateway.run import _AGENT_PENDING_SENTINEL
        demoted_for_subagents = self._agent_has_active_subagents(running_agent)
        demoted_for_compression = False
        if demoted_for_subagents:
            effective_mode = self._demote_interrupt(session_key, "the running agent has active subagents (#30170)")
        elif await self._session_has_compression_in_flight(session_key):
            demoted_for_compression = True
            effective_mode = self._demote_interrupt(session_key, "context compression is in flight (#56391)")
        else:
            effective_mode = "interrupt"
        redirected = False
        steered = False
        steer_delivery = None
        agent_live = running_agent is not None and running_agent is not _AGENT_PENDING_SENTINEL
        plain_text = (
            event.message_type == MessageType.TEXT and not event.media_urls and not event.media_types
        )
        if (
            effective_mode == "interrupt" and plain_text and agent_live
            and getattr(running_agent, "_supports_active_turn_redirect", False) is True
            and hasattr(running_agent, "redirect")
        ):
            call_text = self._steer_text_with_origin((event.text or "").strip(), event)
            accepted_mode = None

            def on_accept(mode: str) -> None:
                nonlocal accepted_mode, steer_delivery
                accepted_mode = mode
                if mode != "steer":
                    return
                try:
                    steer_delivery = self._bind_discord_steer_delivery(
                        event, session_key, running_agent, call_text,
                    )
                except Exception:
                    logger.debug(
                        "Failed to bind Discord steer delivery for %s", session_key,
                        exc_info=True,
                    )
            redirected = self._try_agent_verb(
                running_agent, "redirect", call_text, session_key, on_accept=on_accept,
            )
            steered = redirected and accepted_mode == "steer"
            if not redirected:
                self._cancel_steer_delivery(steer_delivery)
                steer_delivery = None
        # Steer-driven force-backgrounding: while the parent is BLOCKED inside a
        # synchronous delegation (the subagent demotion above), the follow-up can
        # release the blocking waits — the still-running children are adopted onto
        # the async-delegation rail (never stopped) and the text enters the live
        # run as a steer. Sessions without registered waits, or a rail refusal,
        # keep today's queue-behind-the-run demotion.
        force_backgrounded = False
        force_background_ids: Tuple[str, ...] = ()
        steered_text = ""
        if (
            effective_mode == "queue" and demoted_for_subagents and plain_text and agent_live
        ):
            from tools import delegate_tool_forcebg
            if delegate_tool_forcebg.has_eligible_blocking_waits(running_agent):
                call_text = self._steer_text_with_origin((event.text or "").strip(), event)
                # agent.steer() and the rail dispatch can block; keep the event loop free.
                accepted, ids = await asyncio.to_thread(
                    delegate_tool_forcebg.steer_forcing_background, running_agent, call_text
                )
                logger.info(
                    "Busy steer force-background for session %s: %s",
                    session_key, delegate_tool_forcebg.summary(accepted, ids),
                )
                if accepted:
                    steered_text = call_text
                    force_background_ids = tuple(ids)
                    force_backgrounded = bool(ids)
                    # Either way the text landed inside the run as a steer: nothing may
                    # ALSO be queued as a next-turn replay (that would double-deliver).
                    redirected = True
                    if not force_backgrounded:
                        steered = True  # rail refused: plain steer, queue receipt would lie
        if redirected and (turn_state := self._peek_session_state(session_key)):
            turn_state.turn.steered_messages |= message_digests(event)
        return self._BusySteerOutcome(
            effective_mode=effective_mode, demoted_for_subagents=demoted_for_subagents,
            demoted_for_compression=demoted_for_compression, redirected=redirected,
            steered=steered, steer_delivery=steer_delivery,
            force_backgrounded=force_backgrounded,
            force_background_ids=force_background_ids,
            steered_text=steered_text,
        )

    @staticmethod
    def _demote_interrupt(session_key: str, why: str) -> str:
        logger.info("Demoting busy interrupt to queue for session %s because %s", session_key, why)
        return "queue"

    def _try_agent_verb(
        self, running_agent, verb: str, text: str, session_key: str, *,
        event: Optional[MessageEvent] = None, on_accept=None,
    ) -> bool:
        """Call ``running_agent.<verb>(text)`` with its optional acceptance hook."""
        try:
            call_text = self._steer_text_with_origin(text, event) if event else text
            call = getattr(running_agent, verb)
            if on_accept is not None:
                return bool(call(call_text, on_accept=on_accept))
            return bool(call(call_text))
        except Exception as exc:
            logger.warning("Gateway %s failed for session %s: %s", verb, session_key, exc)
            return False

    async def _maybe_react_discord_busy_redirect(
        self, event: MessageEvent, adapter: Any, session_key: str,
    ) -> None:
        """Best-effort ⏩ on one accepted human Discord redirect."""
        if event.source.platform != Platform.DISCORD or getattr(event.source, "is_bot", False):
            return
        reactions_gate = getattr(adapter, "_reactions_enabled", None)
        if not callable(reactions_gate):
            logger.debug("Discord redirect reaction skipped (missing reactions gate) for %s", session_key)
            return
        try:
            if not reactions_gate():
                return
        except Exception:
            logger.debug("Discord redirect reaction gate failed for %s", session_key, exc_info=True)
            return
        add_reaction = getattr(adapter, "_add_reaction", None)
        raw = getattr(event, "raw_message", None)
        if not callable(add_reaction) or raw is None:
            logger.debug("Discord redirect reaction skipped (missing reaction target) for %s", session_key)
            return
        try:
            await add_reaction(raw, "⏩")
        except Exception as exc:
            logger.debug("Discord redirect reaction failed for %s: %s", session_key, exc)

    async def _send_busy_ack(
        self, event: MessageEvent, adapter: Any, session_key: str,
        running_agent: Any, outcome: Any,
    ) -> None:
        try:
            await self._send_busy_ack_message(event, adapter, session_key, running_agent, outcome)
        finally:
            binding = getattr(outcome, "steer_delivery", None)
            if binding is not None:
                binding.finish_acceptance()

    async def _send_busy_ack_message(
        self, event: MessageEvent, adapter: Any, session_key: str,
        running_agent: Any, outcome: Any,
    ) -> None:
        """Send the receipt owned by one resolved busy-message outcome."""
        from gateway.run import _AGENT_PENDING_SENTINEL, _load_gateway_config, _platform_config_key

        effective_mode = outcome.effective_mode
        demoted_for_subagents = outcome.demoted_for_subagents
        demoted_for_compression = outcome.demoted_for_compression
        is_queue_mode = effective_mode == "queue"
        is_redirect_mode = effective_mode == "interrupt" and outcome.redirected
        force_backgrounded = bool(getattr(outcome, "force_backgrounded", False))
        steered = bool(getattr(outcome, "steered", False))

        # This legacy switch covers both the visible ack and its reaction.
        busy_ack_enabled = os.environ.get("HERMES_GATEWAY_BUSY_ACK_ENABLED", "true").lower() == "true"
        if not busy_ack_enabled:
            logger.debug("Busy ack suppressed for session %s", session_key)
            return

        if is_redirect_mode:
            await self._maybe_react_discord_busy_redirect(event, adapter, session_key)

        # Accepted redirects AND released/steered follow-ups are distinct steering
        # inputs, not repeated status pings: each receives an ack even inside the
        # ordinary busy-ack cooldown.
        now = time.time()
        busy_state = self._peek_session_state(session_key)
        last_ack = busy_state.turn.busy_ack_ts if busy_state else 0
        if not (is_redirect_mode or force_backgrounded or steered) and now - last_ack < 30:
            return

        from gateway.display_config import resolve_display_setting

        self._session_state(session_key).turn.busy_ack_ts = now
        status_parts = []
        busy_ack_detail_enabled = bool(
            resolve_display_setting(
                _load_gateway_config(),
                _platform_config_key(event.source.platform),
                "busy_ack_detail",
                True,
            )
        )
        if busy_ack_detail_enabled and running_agent and running_agent is not _AGENT_PENDING_SENTINEL:
            try:
                summary = running_agent.get_activity_summary()
                iteration = summary.get("api_call_count", 0)
                max_iter = summary.get("max_iterations", 0)
                current_tool = summary.get("current_tool")
                start_ts = busy_state.turn.started_ts if busy_state else 0
                if start_ts:
                    elapsed_min = int((now - start_ts) / 60)
                    if elapsed_min > 0:
                        status_parts.append(f"{elapsed_min} min elapsed")
                if max_iter:
                    # sys.maxsize means unbounded — render "iteration N" without
                    # the sentinel denominator (#102806).
                    from agent.session_activity import format_iteration_progress

                    status_parts.append(format_iteration_progress(iteration, max_iter))
                if current_tool:
                    status_parts.append(f"running: {current_tool}")
            except Exception:
                pass

        status_detail = f" ({', '.join(status_parts)})" if status_parts else ""
        if force_backgrounded:
            from tools.delegate_tool_forcebg import busy_receipt

            message = busy_receipt(outcome.force_background_ids, outcome.steered_text)
        elif is_redirect_mode and getattr(outcome, "steered", False):
            message = f"⏩ Steered into current run{status_detail}."
            if getattr(outcome, "steer_delivery", None) is not None:
                message += " Delivery will be confirmed once your message is in the model’s context."
            else:
                message += " Your message will be injected at a safe point in this run."
        elif is_redirect_mode:
            message = (
                f"↪ Redirected current run{status_detail}. "
                f"I'll adjust using your correction."
            )
        elif steered:
            # Queue-mode plain steer (rail refused the force-background adoption):
            # the text landed inside the run; nothing is queued to replay it.
            from tools.delegate_tool_forcebg import steered_queue_receipt

            message = steered_queue_receipt(status_detail)
        elif is_queue_mode and demoted_for_subagents:
            message = (
                f"⏳ Subagent working{status_detail} — your message is queued for "
                f"when it finishes (use /stop to cancel everything)."
            )
        elif is_queue_mode and demoted_for_compression:
            message = (
                f"⏳ Compressing context{status_detail} — your message is queued for "
                f"when it finishes (use /stop to cancel everything)."
            )
        elif is_queue_mode:
            message = (
                f"⏳ Queued for the next turn{status_detail}. "
                f"I'll respond once the current task finishes."
            )
        else:
            message = (
                f"⚡ Interrupting current task{status_detail}. "
                f"I'll respond to your message shortly."
            )

        reply_anchor = self._reply_anchor_for_event(event)
        thread_meta = dict(self._thread_metadata_for_source(event.source, reply_anchor) or {})
        thread_meta["_interim_send"] = True
        try:
            await adapter._send_with_retry(
                chat_id=event.source.chat_id,
                content=message,
                reply_to=event.message_id,
                metadata=thread_meta,
            )
        except Exception as e:
            logger.debug("Failed to send busy-ack: %s", e)

    async def _handle_active_session_busy_message(self, event: MessageEvent, session_key: str) -> bool:
        from gateway.run import _AGENT_PENDING_SENTINEL, _build_media_placeholder

        # Gateway wakes (delegation/background completions) have no external user
        # identity. Admit them before the auth gate — they are not user messages
        # and a reconstructed source without user_id must not drop them.
        if getattr(event, "internal", False) and event.allow_gateway_control:
            adapter = self._adapter_for_source(event.source)
            if adapter and session_key in getattr(adapter, "_pending_messages", {}):
                self._queue_or_replace_pending_event(session_key, event)
                return True
            return False  # base adapter queues silently behind the active turn

        # --- Authorization gate (#17775) ---
        # The cold path (_handle_message) checks _is_user_authorized before
        # creating a session.  The busy path must enforce the same check;
        # otherwise unauthorized users in shared threads (Slack/Discord)
        # can inject messages into an active session they don't own.
        if not self._is_user_authorized(event.source):
            logger.warning(
                "Dropping message from unauthorized user in active session: "
                "user=%s (%s), platform=%s, session=%s",
                event.source.user_id,
                event.source.user_name,
                event.source.platform.value if event.source.platform else "unknown",
                session_key,
            )
            return True  # handled (silently dropped); do not fall through
        # Bot loop guard: a steered or queued follow-up never reaches the cold-path
        # admission, so the budget is charged here.
        if not self._admit_bot_message_for_source(event.source):
            return True
        event._bot_loop_admitted = True

        # --- Draining case (gateway restarting/stopping) ---
        from gateway.overlap_restart import admits_local_drain_turn, admits_owned_work
        if self._draining and not admits_owned_work(self, event.source) \
                and not admits_local_drain_turn(self, event.source):
            adapter = self._adapter_for_source(event.source)
            if not adapter:
                return True

            reply_anchor = self._reply_anchor_for_event(event)
            thread_meta = self._thread_metadata_for_source(event.source, reply_anchor)
            message = self._busy_drain_admission(event, session_key)

            await adapter._send_with_retry(
                chat_id=event.source.chat_id,
                content=message,
                reply_to=event.message_id,
                metadata=thread_meta,
            )
            return True

        # Normal busy case (agent actively running a task)
        adapter = self._adapter_for_source(event.source)
        if not adapter:
            return False  # let default path handle it

        # --- Internal synthetic events must never interrupt/steer ---
        # Async-delegation completions (delegate_agent(background=true)) and
        # background-process completions (terminal notify_on_complete) re-enter
        # the originating session as internal MessageEvents. When the session
        # is busy, treating them like a user TEXT message means interrupt-mode
        # aborts the active turn AND sends a "⚡
        # Interrupting current task" ack — exactly the opposite of the design
        # invariant that a completion surfaces as a NEW turn only when idle and
        # never splices into a running turn. Plugin events carry untrusted
        # payload text, so queue those through the gateway FIFO to keep their
        # security metadata separate from pending user input.
        if getattr(event, "internal", False) and not event.allow_gateway_control:
            self._queue_or_replace_pending_event(session_key, event)
            return True
        if getattr(event, "internal", False):
            return False

        if self._is_turn_of_its_own(session_key, event.source):
            # The other chat's turn is neither interrupted nor steered, and the message is not lost in it.
            self._queue_or_replace_pending_event(session_key, event)
            _busy_state = self._peek_session_state(session_key)
            await self._send_busy_ack(
                event, adapter, session_key, _busy_state.turn.agent if _busy_state else None,
                self._BusySteerOutcome("queue", False, False, False))
            return True

        _busy_state = self._peek_session_state(session_key)
        running_agent = _busy_state.turn.agent if _busy_state else None

        # #30170 — Subagent protection. ``AIAgent.interrupt()`` cascades
        # to every entry in the parent's ``_active_children`` list and
        # aborts in-flight ``delegate_agent`` work. Demote ``interrupt``
        # to ``queue`` when the parent is currently driving subagents so
        # a conversational follow-up doesn't destroy minutes of subagent
        # work. Explicit ``/stop`` and ``/new`` slash commands go through
        # ``_interrupt_and_clear_session`` and are unaffected — the
        # operator still has a way to force-cancel everything.
        # #56391 — Compression protection: context compression is
        # interrupt-protected (#23975), but an interrupt here starts a new
        # turn against the pre-rotation parent session while the
        # still-running compression later rotates the id out from under
        # it, forking orphaned compression siblings.
        # The demotions and the text-only redirect are shared with the
        # _handle_message priority fast-path: one resolver, not two
        # hand-maintained copies.
        outcome = await self._resolve_busy_steer_or_redirect(
            event, session_key, running_agent
        )
        effective_mode = outcome.effective_mode
        demoted_for_subagents = outcome.demoted_for_subagents
        demoted_for_compression = outcome.demoted_for_compression
        redirected = outcome.redirected

        # Store the message so it's processed as the next turn after the
        # current run finishes (or is interrupted).  Skip this for a
        # successful redirect — the text already landed inside the run and
        # must NOT also be replayed as a next-turn user message.
        #
        # Route through _queue_or_replace_pending_event (the same FIFO
        # infrastructure used by busy queue-mode and /queue) rather than a
        # raw merge_pending_message_event(merge_text=True). The raw merge
        # newline-joins consecutive TEXT follow-ups into a SINGLE pending
        # turn, destroying message boundaries — so two separate user
        # messages sent while the agent was busy (interrupt mode) arrived as
        # one mashed-together turn (#43066 sub-bug 2). The FIFO path gives each text its own
        # turn in arrival order while still preserving photo-burst / album
        # merge semantics for media.
        if not redirected:
            self._queue_or_replace_pending_event(session_key, event)

        # If not demoted to queue, interrupt the running agent immediately.
        # This aborts in-flight tool calls and causes the agent loop to exit
        # at the next check point.
        if (
            effective_mode == "interrupt"
            and not redirected
            and running_agent
            and running_agent is not _AGENT_PENDING_SENTINEL
        ):
            try:
                _interrupt_text = event.text
                _media_urls = getattr(event, "media_urls", None) or []
                if not _interrupt_text and _media_urls:
                    _interrupt_text = _build_media_placeholder(event)
                running_agent.interrupt(_interrupt_text)
            except Exception:
                pass  # don't let interrupt failure block the ack

        await self._send_busy_ack(event, adapter, session_key, running_agent, outcome)

        return True

    # Slash name → handler method is ``_handle_<name>_command`` (``-`` → ``_``) except these.
    _COMMAND_HANDLER_ALIASES = {
        "bg": "_handle_background_command",
        "setnotify": "_handle_set_notify_command",
        "clearnotify": "_handle_clear_notify_command",
    }
    # Ordinary slash handlers shared by idle and busy dispatch.
    _PLAIN_COMMANDS = (
        "status", "context", "restart", "pause", "agents", "bg", "btw",
        "subgoal", "verbose", "help",
        "commands", "profile", "update", "version",
    )
    # Dispatched only on the idle path (busy dispatch has its own allowlist).
    _IDLE_COMMANDS = (
        "whoami", "platform", "stop", "memory", "skills",
        "codex-runtime", "suggestions", "save", "retry", "model",
        "setnotify", "clearnotify", "compress", "insights", "reload-mcp", "reload-skills",
        "debug", "title", "resume", "sessions", "branch", "rollback", "diff",
        "loop", "refine", "review",
    )

    def _command_handler_table(self, names) -> Dict[str, Any]:
        return {
            name: getattr(
                self, self._COMMAND_HANDLER_ALIASES.get(name, f"_handle_{name.replace('-', '_')}_command"),
            )
            for name in names
        }

    def _gateway_plain_command_handlers(self):
        """Return ordinary slash handlers shared by idle and busy dispatch."""
        return self._command_handler_table(self._PLAIN_COMMANDS)

    async def _send_command_ack(self, source, text: str, label: str) -> None:
        """Best-effort acknowledgment for a slash command that falls through to agent processing."""
        try:
            adapter = self._delivery_adapter_for(source)
            if adapter:
                await adapter.send(
                    str(source.chat_id), text, metadata=self._thread_metadata_for_source(source)
                )
        except Exception:
            logger.debug("%s ack send failed", label, exc_info=True)

    def _gateway_idle_command_handlers(self):
        """Slash handlers dispatched only on the idle path (busy dispatch has its own allowlist)."""
        return self._command_handler_table(self._IDLE_COMMANDS)

    # busy_handler key (hermes_cli/commands.py CommandDef) → mid-run variant ``_busy_<key>_command``.
    _BUSY_SPECIAL_HANDLERS: Dict[str, str] = {
        k: f"_busy_{k}_command" for k in ("stop", "new", "incognito", "queue", "loop")
    }

    async def _dispatch_busy_slash_command(self, event: MessageEvent, cmd_def, quick_key: str, source):
        """Dispatch a recognized slash command while an agent is running.

        Order: ``busy_handler`` (mid-run variant) → ``busy_policy == "dispatch"`` (normal handler)
        → catch-all reject text. Rejecting is required rather than falling through to
        interrupt + discard: commands like /insights, /title,
        /resume, /retry, /undo, /compress, /reload-mcp, /setnotify (all
        registered as Discord slash commands) would interrupt the agent AND get silently
        discarded by the slash-command safety net, producing a zero-char response.
        See #5057, #6252, #10370.

        1. ``busy_handler`` — special mid-run variant (e.g. /goal's control-verb whitelist, /queue's FIFO
        enqueue, /model's custom reject text). 2. 3. See #5057, #6252, #10370.
        """
        name = cmd_def.name
        policy = getattr(cmd_def, "busy_policy", "reject")
        handler_key = getattr(cmd_def, "busy_handler", None)
        if handler_key:
            special = self._BUSY_SPECIAL_HANDLERS.get(handler_key)
            if special is not None:
                return await getattr(self, special)(event, quick_key, source)
            reject_text = self._BUSY_REJECT_TEXT.get(handler_key)
            if reject_text is not None:
                return reject_text
        if policy in ("dispatch", "interrupt_then_dispatch"):
            plain = self._gateway_plain_command_handlers().get(name)
            if plain is not None:
                return await plain(event)
            logger.warning(
                "busy_policy=%s for /%s has no mid-run handler — "
                "falling back to busy-reject", policy, name,
            )

        return (
            f"⏳ Agent is running — `/{name}` can't run "
            f"mid-turn. Wait for the current response or `/stop` first."
        )

    async def _handle_pause_command(self, event: MessageEvent):
        """`/pause [reason]` engages the global emergency stop; `/pause off` lifts it (the estop gate
        lets slash commands through while paused so messaging-only operators are never locked out)."""
        from agent import estop
        args = (event.get_command_args() or "").strip()
        if args.lower() in {"off", "resume", "stop", "disengage"}:
            if estop.disengage():
                return "▶️ Resumed — new work is accepted again."
            return "Mesmer wasn't paused."
        state = estop.get_state()
        if state is not None and not args:
            suffix = f" (reason: {state.get('reason')})" if state.get("reason") else ""
            return f"⏸️ Mesmer is already paused{suffix}. Use `/pause off` to resume."
        estop.engage(reason=args or None)
        suffix = f" (reason: {args})" if args else ""
        return (
            f"⏸️ Paused{suffix}. New cron/gateway work is on hold; "
            "in-flight work finishes normally. Use `/pause off` to resume."
        )

    async def _busy_stop_command(self, event: MessageEvent, quick_key: str, source):
        # Hard-kill: a soft interrupt can't reach a truly hung executor thread.
        from gateway.run import _INTERRUPT_REASON_STOP
        await self._interrupt_and_clear_session(
            quick_key, source, interrupt_reason=_INTERRUPT_REASON_STOP, invalidation_reason="stop_command",
        )
        logger.info("STOP for session %s — agent interrupted, session lock released", quick_key)
        return EphemeralReply(t("gateway.stop.stopped"))

    async def _busy_new_command(self, event: MessageEvent, quick_key: str, source):
        # /reset and /new bypass the running-agent guard (else they'd queue as user text and replay
        # into the same broken history); clear pending messages so the old text doesn't replay.
        from gateway.run import _INTERRUPT_REASON_RESET
        # Interrupt the agent first, then clear the adapter's pending queue so the stale "/reset" text
        # doesn't get re-processed as a user message after the interrupt completes. See #2170.
        await self._interrupt_and_clear_session(
            quick_key, source, interrupt_reason=_INTERRUPT_REASON_RESET, invalidation_reason="new_command",
        )
        self._drop_queued_events(quick_key)
        return await self._handle_reset_command(event)

    async def _busy_incognito_command(self, event: MessageEvent, quick_key: str, source):
        # Same shape as _busy_new_command: the reset must bypass the running-agent guard, and the
        # incognito flag is stamped on the NEW entry only after the reset lands.
        from gateway.run import _INTERRUPT_REASON_RESET
        await self._interrupt_and_clear_session(
            quick_key, source, interrupt_reason=_INTERRUPT_REASON_RESET, invalidation_reason="incognito_command",
        )
        self._drop_queued_events(quick_key)
        return await self._handle_incognito_command(event)

    async def _busy_queue_command(self, event: MessageEvent, quick_key: str, source):
        # Each /queue is its own full agent turn, run FIFO after the current run; never merged.
        queued_text = event.get_command_args().strip()
        # A /queue carrying media or reply context is valid with no prompt text (image caption).
        has_media = bool(getattr(event, "media_urls", None))
        if not queued_text and not has_media:
            return "Usage: /queue <prompt>"
        adapter = self._delivery_adapter_for(source)
        if adapter:
            self._enqueue_fifo(quick_key, MessageEvent(
                text=queued_text, message_type=event.message_type if has_media else MessageType.TEXT,
                source=event.source, raw_message=event.raw_message, message_id=event.message_id,
                media_urls=list(getattr(event, "media_urls", []) or []),
                media_types=list(getattr(event, "media_types", []) or []),
                media_text_inlined=list(getattr(event, "media_text_inlined", []) or []),
                reply_to_message_id=event.reply_to_message_id, reply_to_text=event.reply_to_text,
                reply_to_author_id=event.reply_to_author_id,
                reply_to_author_name=event.reply_to_author_name,
                reply_to_is_own_message=event.reply_to_is_own_message, auto_skill=event.auto_skill,
                channel_prompt=event.channel_prompt, channel_context=event.channel_context,
                internal=event.internal, timestamp=event.timestamp,
            ), adapter)
        depth = self._queue_depth(quick_key, adapter=adapter)
        return "Queued for the next turn." + (f" ({depth} queued)" if depth > 1 else "")

    async def _busy_goal_command(self, event: MessageEvent, quick_key: str, source):
        # Control verbs are safe mid-run (state only); setting new goal text is rejected so we don't
        # race a second continuation against the current turn. wait/gate take an argument.
        from hermes_cli.goal_command import is_goal_control

        if is_goal_control(event.get_command_args() or ""):
            return await self._handle_goal_command(event)
        return "Agent is running — use /goal status / pause / clear / wait mid-run, or /stop before setting a new goal."

    async def _busy_loop_command(self, event: MessageEvent, quick_key: str, source):
        # Mirrors /goal: control verbs are safe mid-run; a new loop is rejected.
        _loop_arg = (event.get_command_args() or "").strip().lower()
        if not _loop_arg or _loop_arg in {"status", "pause", "resume", "stop", "clear", "cancel", "help", "--help", "-h"}:
            return await self._handle_loop_command(event)
        return "Agent is running — use /loop status / pause / stop mid-run, or /stop before setting a new loop."

    def _check_slash_access(self, source: SessionSource, canonical_cmd: str) -> Optional[str]:
        """Denial message if ``source`` cannot run ``canonical_cmd``, else None (both dispatch paths
        use it so an in-flight agent can't bypass admin gating; no ``allow_admin_from`` → None)."""
        from gateway.slash_access import policy_for_source as _policy_for_source
        if not canonical_cmd:
            return None
        policy = _policy_for_source(self.config, source)
        if not policy.enabled or policy.can_run(source.user_id, canonical_cmd):
            return None
        logger.info(
            "Slash command /%s denied for %s:%s (not admin, not in user_allowed_commands)",
            canonical_cmd, source.platform.value if source.platform else "?", source.user_id,
        )
        allowed_preview = sorted(policy.user_allowed_commands)
        if allowed_preview:
            suffix = (
                "You can run: " + ", ".join(f"/{c}" for c in allowed_preview[:12])
                + ("…" if len(allowed_preview) > 12 else "") + ". Use /whoami for the full list."
            )
        else:
            suffix = (
                "No slash commands are enabled for non-admins on this platform. Ask an admin to "
                "add you to allow_admin_from or to set user_allowed_commands."
            )
        return f"⛔ /{canonical_cmd} is admin-only here. {suffix}"

    def _same_chat_runs(self, source: SessionSource, own_key: str) -> List[Tuple[str, str, str]]:
        """``(key, chat_type, tail)`` for every OTHER running turn in the caller's chat (``tail`` is
        the key text after the chat id, ``""`` when the key ends there).

        The namespace comes from ``own_key`` — the session store's own answer, so a named-profile
        stop matches that profile's runs and never a literal. ``_snapshot_running_agents`` already
        drops the pending sentinel (a session still being set up has no agent). Callers gate on
        authorization; ``own_key`` is excluded. Both tiers share one call.
        """
        chat_id = str(getattr(source, "chat_id", None) or "")
        if not chat_id:
            return []
        if source.chat_type == "dm" and source.platform == Platform.WHATSAPP:
            # Match the same text build_session_key keyed: WhatsApp DM chat ids are canonicalised
            # there, so a raw JID/LID alias would never line up with the stored key.
            chat_id = canonical_whatsapp_identifier(chat_id) or chat_id
        namespace = ":".join(own_key.split(":", 2)[:2])
        prefix = f"{namespace}:{source.platform.value}:"
        scope_id = str(getattr(source, "scope_id", None) or "") or None
        runs = []
        for key in self._snapshot_running_agents():
            if key == own_key:
                continue
            parsed = _same_chat_key_slots(key, prefix=prefix, chat_id=chat_id, scope_id=scope_id)
            if parsed is not None:
                runs.append((key, parsed[0], parsed[1]))
        return runs

    def _sibling_thread_run_keys(
        self, source: SessionSource, runs: List[Tuple[str, str, str]],
    ) -> List[str]:
        """Keys from ``runs`` belonging to OTHER participants in the caller's own thread (per-user
        thread mode keys are ``...:{thread_id}:{user_id}``, so another user's run is invisible to the
        caller's own ``/stop``). Callers still gate on authz."""
        thread_id = str(getattr(source, "thread_id", None) or "")
        chat_type = getattr(source, "chat_type", None) or ""
        if not thread_id or not chat_type:
            return []
        return [
            key
            for key, key_chat_type, tail in runs
            if key_chat_type == chat_type and _tail_has_slot(tail, thread_id)
        ]

    def _chat_scoped_run_keys(
        self, source: SessionSource, runs: List[Tuple[str, str, str]],
    ) -> List[str]:
        """Keys from ``runs`` for ANY session of the same chat, whatever the chat_type/thread/
        participant slots. Two supported shapes make a /stop key miss a run in the same chat (found
        via Slack's native stop button, gateway-gateway#286): a top-level channel turn keys
        ``channel`` while an in-thread /stop normalizes to ``thread``, and rolling-DM configs key
        without the thread slot the stop carries. "/stop" means "stop what's running in THIS chat",
        which is also what lets a human stop a peer's per-sender group run (see ``_same_chat_runs``).

        A stop sent from INSIDE a thread only reaches runs whose own thread slot is that thread (or
        that carry no thread slot at all — the rolling-DM shape). Anything else in the channel is a
        different conversation: another reply thread, or a peer's top-level run. Callers gate on
        authz.
        """
        thread_id = str(getattr(source, "thread_id", None) or "")
        return [
            key
            for key, _key_chat_type, tail in runs
            if not thread_id or not tail or _tail_has_slot(tail, thread_id)
        ]


    async def _handle_suggestions_command(self, event: MessageEvent) -> str:
        """/suggestions via the shared handler (origin = event source so jobs deliver back here)."""
        from gateway.run import _command_origin_for_source
        try:
            from hermes_cli.suggestions_cmd import handle_suggestions_command
            return handle_suggestions_command(
                (event.get_command_args() or "").strip(),
                origin=_command_origin_for_source(event.source), surface="gateway",
            )
        except Exception as e:
            logger.debug("suggestions command failed: %s", e)
            return f"Suggestions command failed: {e}"

    async def _handle_blueprint_command(self, event: MessageEvent):
        """/blueprint via the shared handler (origin = event source so jobs deliver back here)."""
        from gateway.run import _command_origin_for_source
        try:
            from hermes_cli.blueprint_cmd import handle_blueprint_command
            return handle_blueprint_command(
                (event.get_command_args() or "").strip(),
                origin=_command_origin_for_source(event.source), surface="gateway",
            )
        except Exception as e:
            logger.debug("blueprint command failed: %s", e)
            from hermes_cli.blueprint_cmd import BlueprintCommandResult
            return BlueprintCommandResult(f"Cron blueprint command failed: {e}")


    async def _request_slash_confirm(
        self, *, event: MessageEvent, command: str, title: str, message: str, handler,
        include_always: bool = True, user_id: Optional[str] = None,
    ) -> Optional[str]:
        """Ask the user to confirm a slash command and invoke ``handler(choice)``; with ``user_id``,
        only that person can answer."""
        from tools import slash_confirm as _slash_confirm_mod
        source = event.source
        session_key = self._session_key_for_source(own_session_source(source))
        # object.__new__ test runners lack the counter; fall back to a local one.
        counter = getattr(self, "_slash_confirm_counter", None)
        if counter is None:
            import itertools as _itertools
            counter = self._slash_confirm_counter = _itertools.count(1)
        confirm_id = f"{next(counter)}"

        # Register FIRST so a fast button click cannot race the send_slash_confirm return.
        choices = ("once", "always", "cancel") if include_always else ("once", "cancel")
        _slash_confirm_mod.register(
            session_key, confirm_id, command, handler, allowed_choices=choices, user_id=user_id)

        adapter = self._delivery_adapter_for(source)
        metadata = self._thread_metadata_for_source(source, self._reply_anchor_for_event(event))

        if adapter is not None:
            try:
                button_result = await adapter.send_slash_confirm(
                    chat_id=source.chat_id, title=title, message=message, session_key=session_key,
                    confirm_id=confirm_id, metadata=metadata, include_always=include_always,
                    **({"user_id": user_id} if user_id else {}),
                )
                if button_result and getattr(button_result, "success", False):
                    return None  # buttons rendered — no redundant text ack
                # P5(b): distinguish a connector egress DECLINE from a lane
                # failure. On a decline the connector refused this destination,
                # so returning `message` as the direct reply would deliver the
                # very content it refused, as text, to the same chat. Suppress
                # the fallback and tear down the registration — no card
                # rendered, so a later reply must not be captured as an answer
                # to an invisible prompt.
                #
                # Classify the STRUCTURED response: a code-only decline has no marker colon in its
                # rendered text, and an ambiguous result is not a definite refusal.
                # and an ambiguous result must not be treated as a definite
                # refusal.
                from gateway.relay.egress import declined_send

                _confirm_err = getattr(button_result, "error", None)
                if declined_send(button_result):
                    logger.warning(
                        "slash-confirm DECLINED by the connector's egress "
                        "guard for %s on %s — suppressing the text fallback: %s",
                        command, source.platform, _confirm_err,
                    )
                    _slash_confirm_mod.clear(session_key)
                    return None
            except Exception as exc:
                logger.debug("send_slash_confirm failed for %s on %s: %s", command, source.platform, exc)
        # Text fallback — the prompt message itself is the direct reply.
        return message

    def _read_user_config(self) -> Dict[str, Any]:
        """Raw config.yaml for gate lookups that must see on-disk changes without a restart."""
        try:
            from hermes_cli.config import load_config
            cfg = load_config()
        except Exception:
            return {}
        return cfg if isinstance(cfg, dict) else {}
