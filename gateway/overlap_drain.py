"""Events a draining gateway received but may not run.

``overlap_restart.handoff_overlap_event`` moves one event to the newest gateway.
This module decides what happens when that is not possible at the moment, and
offers what stayed here again until a newer gateway takes it. What still has no
taker when the process stops goes to the shutdown flush with the rest of the queue.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Iterator, Optional

from gateway.generations import drain_placement
from gateway.overlap_restart import _overlap_adapter, handoff_overlap_event
from gateway.platforms.event import ProcessingOutcome, awaits_turn, settle_replay_completion

logger = logging.getLogger(__name__)

_FINAL_HANDOVER_SECONDS = 10.0


def _queue(runner: Any, session_key: str) -> list:
    return runner._session_state(session_key).conversation.queued_events


async def settle_refused_event(
    runner: Any, event: Any, session_key: str, refusal: str,
) -> Optional[str]:
    """Place an event the drain gate stopped; returns what to answer its sender.

    Only a person can send a message again, so only a person gets the refusal. A
    notification that no gateway can take now stays queued for the next offer,
    and a background result stays with the ledger that will offer it again.
    """
    if await handoff_overlap_event(runner, event, session_key, require_successor_ready=True):
        return None
    placement = drain_placement(
        stored=awaits_turn(event), internal=event.internal is True, queued=False)
    if placement == "park":
        _queue(runner, session_key).append(event)
        event._gateway_processing_deferred = True
    return refusal if placement == "refuse" else None


def keep_follow_up(runner: Any, adapter: Any, session_key: str, event: Any) -> None:
    """Return a follow-up whose turn may not start here to the head of the queue.

    The adapter's slot is emptied behind it: the slot is drained as soon as the
    current turn ends, which would take the next event ahead of this one.
    """
    if drain_placement(stored=callable(getattr(event, "_gateway_replay_completion", None)),
                       internal=event.internal is True, queued=True) == "decline":
        settle_replay_completion(event, ProcessingOutcome.DEFERRED)
        return
    staged = adapter._pending_messages.pop(session_key, None)
    _queue(runner, session_key)[:0] = [item for item in (event, staged) if item is not None]


def _queued_chats(runner: Any) -> Iterator[tuple[str, Any]]:
    """Chats with queued events on a transport that can hand them over, with its adapter."""
    for session_key, queue in list(dict(getattr(runner, "_queued_events", None) or {}).items()):
        adapter = _overlap_adapter(runner, queue[0].source) if queue else None
        if adapter is not None:
            yield session_key, adapter


def _chat_is_busy(runner: Any, adapter: Any, session_key: str) -> bool:
    return (session_key in adapter._active_sessions or session_key in adapter._session_tasks
            or (runner._running_agents or {}).get(session_key) is not None)


async def hand_over_queued_events(runner: Any) -> None:
    """Offer the queued events of every idle chat to the newest gateway, in order.

    A chat that still runs a turn here keeps its queue: the turn may consume it,
    and its transcript is not complete before the turn ends.
    """
    lock = getattr(runner, "_queued_handover_lock", None)
    if lock is None:
        lock = runner._queued_handover_lock = asyncio.Lock()
    async with lock:
        for session_key, adapter in _queued_chats(runner):
            while (queue := _queue(runner, session_key)) and not _chat_is_busy(
                    runner, adapter, session_key):
                event, accepted = queue.pop(0), False
                try:
                    accepted = await handoff_overlap_event(runner, event, session_key)
                except Exception:
                    logger.exception("Could not hand over a queued event of %s", session_key)
                finally:
                    if not accepted:
                        _queue(runner, session_key).insert(0, event)
                if not accepted:
                    break


async def hand_over_before_stop(runner: Any) -> None:
    """Make the last offer once the final turn ended.

    The turn is no longer counted as active work while its answer is still being
    delivered, so its chat is waited for first. The offer is never cancelled: an
    event the hub is just accepting must not also be kept here.
    """
    async def offer() -> None:
        answers = [adapter._session_tasks[key] for key, adapter in _queued_chats(runner)
                   if key in adapter._session_tasks]
        if answers:
            await asyncio.wait(answers)
        await hand_over_queued_events(runner)

    if any(_queued_chats(runner)):
        _done, late = await asyncio.wait(
            {asyncio.create_task(offer())}, timeout=_FINAL_HANDOVER_SECONDS)
        if late:
            logger.warning("Queued events were not handed over within %.0fs; stopping anyway",
                           _FINAL_HANDOVER_SECONDS)
