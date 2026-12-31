"""Let the session of one chat handle a message that arrived in another.

A plugin's ``resolve_session_route`` hook can name the session a thread message belongs to, for
example the one that opened the thread. ``SessionSource.route`` then carries that session, while the
source keeps naming the thread, so the answer, typing and prompts stay there.

* The named session takes the message only while it is live and the sender may use it, checked on
  arrival and again when the turn starts. Otherwise the sender gets a session of their own in the
  thread, which the thread's other participants cannot reach.
* A routed message is a turn of its own, answered in its own chat. It waits for a running turn
  instead of interrupting or joining it, and so does whatever arrives while another chat's turn runs.
* Slash commands act on the sender's own session in the thread, not on the named one.
"""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import json
import logging
from typing import TYPE_CHECKING, Any, List, Optional, Tuple
from weakref import WeakValueDictionary

from gateway.session_identity import replace_source, restore_identity, transport_profile_of

if TYPE_CHECKING:
    from gateway.session import SessionSource

logger = logging.getLogger(__name__)

ROUTE_HOOK = "resolve_session_route"
# Session metadata: the session was opened with the other one's last messages / the user chose
# another session for this thread / the chat the running turn answers in.
_SEEDED, _DETACHED, _RESUME = "route_seeded", "route_detached", "resume_route"
# These may act on the named session, but only on a turn started from the same thread.
_OWN_TURN_COMMANDS = frozenset({"stop", "approve", "deny"})
_HISTORY_CHARS, _HISTORY_MESSAGE_CHARS = 8000, 2000


@dataclasses.dataclass(frozen=True)
class SessionRoute:
    note: str = ""  # told to the model with this message only
    session_key: str = ""  # lane that runs the turn; "" = the source's own
    session_id: str = ""  # the session the hook named; a newer one in that lane is not it
    home: Optional["SessionSource"] = None  # the lane's own chat
    history_id: str = ""  # session whose last messages open the sender's own one


def _route(source: Any) -> Optional[SessionRoute]:
    route = getattr(source, "route", None)
    return route if isinstance(route, SessionRoute) else None


def is_routed(source: Any) -> bool:
    return _route(source) is not None


def runs_elsewhere(source: Any) -> bool:
    """Whether another chat's session handles *source*."""
    return bool((route := _route(source)) and route.session_key)


def home_source(source: Any) -> Any:
    """The source of the chat whose session handles *source*."""
    if (route := _route(source)) is None:
        return source
    return route.home or replace_source(source, route=None)


def _participant_source(source: Any) -> Any:
    return replace_source(source, route=None, participant_session=True)


def own_session_source(source: Any) -> Any:
    """*source* as the sender's own session in its chat has it, when another chat's session handles it."""
    return _participant_source(source) if runs_elsewhere(source) else source


def _surface(source: Any) -> Tuple[str, str]:
    return str(source.chat_id or ""), str(source.thread_id or "")


def routed_from(source: Any) -> Optional[Tuple[str, str]]:
    """The chat *source*'s message is answered in, when another chat's session handles it."""
    return _surface(source) if runs_elsewhere(source) else None


def _log_refusal(session_key: str, source: Any, reason: str) -> None:
    logger.info("Session %s does not handle a message in %s: %s", session_key,
                source.thread_id or source.chat_id, reason)


class GatewaySessionRouteMixin:
    """Resolving a route, holding it to its rules, and what the model is told about it."""

    # ------------------------------------------------------------------ on arrival

    async def _route_inbound_event(self, event: Any) -> None:
        """Give a thread message its route, before anything derives a session key from it."""
        if getattr(event, "internal", False) or not event.source.thread_id:
            return
        source = replace_source(event.source, route=None, participant_session=False)
        locks = self.__dict__.setdefault("_route_locks", WeakValueDictionary())
        # Messages of one thread keep their order while the hook runs.
        async with locks.setdefault(self._session_key_for_source(source), asyncio.Lock()):
            try:
                event.source = await asyncio.to_thread(self._resolve_route, event, source)
            except Exception:
                event.source = source
                logger.warning("Could not resolve the session of a message in thread %s; the thread's own takes it",
                               source.thread_id, exc_info=True)

    def _resolve_route(self, event: Any, source: Any) -> Any:
        from hermes_cli.lifecycle import has_hook, invoke_hook

        with self._profile_scope_for_source(source):
            if not has_hook(ROUTE_HOOK):
                return source
            results = invoke_hook(
                ROUTE_HOOK, platform=source.platform.value, chat_id=str(source.chat_id or ""),
                thread_id=str(source.thread_id), parent_chat_id=str(source.parent_chat_id or ""),
                user_id=str(source.user_id or ""))
        found = next((r for r in results if isinstance(r, dict)), None)
        if found is None:
            return source
        note, key, session_id, user_id = (
            str(found.get(name) or "") for name in ("note", "session_key", "session_id", "user_id"))
        if not key:
            return replace_source(source, route=SessionRoute(note))
        if user_id != str(source.user_id or ""):
            _log_refusal(key, source, "the sender is not the user it was named for")
            return replace_source(source, route=SessionRoute(note))
        own = _participant_source(source)
        own_key = self._session_key_for_source(own)
        detached = self.session_store.get_session_metadata(own_key, _DETACHED, False)
        command = event.get_command()
        if not command or command in _OWN_TURN_COMMANDS and self._turn_surface(key) == _surface(source):
            home = None
            if detached:
                refusal = "the sender chose another session for this thread"
            elif self._awaits_input(own_key, event):
                refusal = "the sender's own session in this thread awaits the message"
            else:
                home, refusal = self._route_home(source, key, session_id)
            if home:
                return replace_source(source, route=SessionRoute(note, key, session_id, home))
            _log_refusal(key, source, refusal)
        return replace_source(own, route=SessionRoute(note, history_id="" if detached else session_id))

    def _awaits_input(self, session_key: str, event: Any) -> bool:
        """Whether that session is in the middle of something *event* is meant for."""
        from tools import clarify_gateway, slash_confirm

        state = self._peek_session_state(session_key)
        slash_confirm.clear_if_stale(session_key)
        return bool(
            state and (state.turn.agent or state.persistent.update_prompt_pending)
            or clarify_gateway.get_pending_for_session(session_key, include_choice_prompts=True)
            or slash_confirm.get_pending(session_key) and self._slash_confirm_choice(event))

    def _tip_row(self, session_key: str, session_id: str) -> Optional[dict]:
        """The database row of the session that *session_id* goes on in after its compressions."""
        db = self.session_store._db_for_key(session_key)
        return db.get_session(db.get_compression_tip(session_id) or session_id)

    def _route_home(self, source: Any, session_key: str, session_id: str) -> Tuple[Any, str]:
        """The chat of the named session if it is live and *source*'s sender may use it, else None
        and the check that refused it."""
        store = self.session_store
        entry = store.lookup_by_session_key(session_key)
        origin = entry and entry.origin
        own_key = self._session_key_for_source(replace_source(source, route=None))
        if not origin:
            return None, "its chat is not on record"
        if entry.suspended:
            return None, "it is suspended"
        if store._profile_from_session_key(session_key) != store._profile_from_session_key(own_key):
            return None, "it belongs to another profile"
        if not self._may_use_session_of(origin, source):
            return None, "the sender may not use its chat"
        row = self._tip_row(session_key, entry.session_id)
        if not row:
            return None, "it is not in the database"
        if row["end_reason"]:
            return None, f"it ended ({row['end_reason']})"
        if row["id"] != (store._db_for_key(session_key).get_compression_tip(session_id) or session_id):
            return None, "its chat went on to another session"
        # Entries written before the field existed name no receiving bot; the row may. Either can
        # refuse, and without any the bot is unknown: neither the origin nor the key tells it.
        receiver, recorded = transport_profile_of(source), {entry.transport_profile}
        if self._multiplex_on():
            recorded = set(filter(None, (entry.transport_profile, row["transport_profile"])))
        if recorded != {receiver}:
            return None, (f"its receiving bot is {' and '.join(sorted(map(str, recorded))) or 'unknown'}, "
                          f"the message came through {receiver}")
        home = self._get_cached_session_source(session_key) or origin
        if self._is_shared_session_source(home):
            home = dataclasses.replace(
                home, user_id=source.user_id, user_id_alt=source.user_id_alt, user_name=source.user_name)
        # The receiving bot's provenance on the origin's chat.
        home = replace_source(source, **{f.name: getattr(home, f.name) for f in dataclasses.fields(home)})
        if self._session_key_for_source(home) != session_key:
            return None, "its chat now has another session key"
        return home, ""

    def _may_use_session_of(self, origin: Any, source: Any) -> bool:
        return origin.platform == source.platform and (
            str(origin.user_id) == str(source.user_id) or self._is_shared_session_source(origin))

    # ------------------------------------------------------------------ while it waits

    def _turn_surface(self, session_key: str) -> Optional[Tuple[str, str]]:
        """The chat a running turn answers in, when that is not the session's own."""
        state = self._peek_session_state(session_key)
        return getattr(state.turn, "routed_from", None) if state else None

    def _is_turn_of_its_own(self, session_key: str, source: Any) -> bool:
        """Whether a message must wait for the running turn: one of the two is routed."""
        return is_routed(source) or self._turn_surface(session_key) is not None

    def _answers_prompt(self, session_key: str, source: Any) -> bool:
        """A prompt is answered in the chat where the running turn asked it."""
        return self._turn_surface(session_key) == routed_from(source)

    def _leave_followup_to_delivery(self, session_key: str, adapter: Any, source: Any) -> bool:
        """Keep the next queued message for the adapter, which delivers each to its own chat.

        The in-turn drain answers follow-ups in the chat of the turn that is ending.
        """
        slot, overflow = adapter._pending_messages, self._overflow_queue(session_key)
        upcoming = slot.get(session_key) or (overflow[0] if overflow else None)
        if upcoming is None or not (is_routed(source) or is_routed(upcoming.source)):
            return False
        if session_key not in slot:
            slot[session_key] = self._promote_queued_event(session_key, adapter, None)
        return True

    def _starts_ahead_of_queue(self, session_key: str, event: Any, adapter: Any) -> bool:
        """Whether *event* runs now although messages are queued: it came first in line, or one of them is
        routed. Orphan rescue would answer a routed one in the wrong chat, and would overtake an *event*
        that came off the queue itself.
        """
        overflow = self._overflow_queue(session_key)
        if not overflow:
            return False
        if not (is_routed(event.source) or is_routed(overflow[0].source)) and (
                not getattr(event, "_gateway_queue_head", False) or self._internal_event_is_next(session_key)):
            return False
        if session_key not in adapter._pending_messages:
            self._promote_queued_event(session_key, adapter, event)
        return True

    # ------------------------------------------------------------------ when its turn starts

    async def _route_still_holds(self, event: Any, source: Any) -> bool:
        """False when the named session ended while the message waited; it is then routed afresh."""
        route = _route(source)
        if not runs_elsewhere(source):
            return True
        home, refusal = await asyncio.to_thread(self._route_home, source, route.session_key, route.session_id)
        if home:
            return True
        if getattr(event, "internal", False):
            # A turn going on after a restart: nothing would route it afresh, and its session is gone.
            logger.info("Not resuming a turn of %s: %s", route.session_key, refusal)
            return False
        again = copy.copy(event)
        again._goal_intent_task = None  # classified for the session that ended
        again._gateway_queue_head = False  # it came off the queue of that session
        event._gateway_processing_deferred = True  # the copy is what gets processed
        await self._intake_adapter_for(source).handle_message(again)
        return False

    async def _remember_route(self, session_key: str, source: Any = None) -> None:
        """Record the chat a routed turn answers in, until it has: a restart may come in between."""
        kept = None
        if runs_elsewhere(source):
            kept = {"source": replace_source(source, route=None).to_dict(),
                    "note": source.route.note, "session_id": source.route.session_id}
        try:
            if kept != self.session_store.get_session_metadata(session_key, _RESUME, None):
                await self.async_session_store.set_session_metadata(session_key, _RESUME, kept)
        except Exception:
            logger.warning("Could not record where the turn of %s is answered", session_key, exc_info=True)

    def _resume_source(self, entry: Any) -> Any:
        """The source of the turn a restart cuts off: the chat it came from, else the session's own."""
        from gateway.session import SessionSource

        own = self._restored_source(entry)
        if not (kept := (getattr(entry, "metadata", None) or {}).get(_RESUME)):
            return own
        try:
            source = SessionSource.from_dict(kept["source"])
            transport = entry.transport_profile or (
                self._tip_row(entry.session_key, entry.session_id) or {}).get("transport_profile")
            restore_identity(source, runner=self, transport_profile=transport)
            home, refusal = self._route_home(source, entry.session_key, kept["session_id"])
        except Exception:
            logger.warning("Could not restore where the turn of %s is answered", entry.session_key, exc_info=True)
            return own
        if home is None:
            _log_refusal(entry.session_key, source, refusal)
            return own
        return replace_source(
            source, route=SessionRoute(kept["note"], entry.session_key, kept["session_id"], home))

    async def _route_notes(self, source: Any, session_key: str) -> List[str]:
        """What the model is told with a routed message, besides its text."""
        route = _route(source)
        if route is None:
            return []
        notes = [route.note]
        if route.history_id and not await asyncio.to_thread(self._has_route_history, session_key):
            history = await asyncio.to_thread(self._route_history, source, session_key, route.history_id)
            await self.async_session_store.set_session_metadata(session_key, _SEEDED, True)
            if history:
                notes.insert(0, "[This message belongs to another conversation, which you do not continue here. "
                                f"Its last messages:\n{history}]")
        return [note for note in notes if note]

    def _has_route_history(self, session_key: str) -> bool:
        """Whether the session was given the history and still holds it: taking back its first message
        cuts the history too."""
        store = self.session_store
        return bool(store.get_session_metadata(session_key, _SEEDED, False)
                    and store._db_for_key(session_key).get_active_message_ids(store.peek_session_id(session_key)))

    def _route_history(self, source: Any, session_key: str, session_id: str) -> str:
        from agent.message_content import flatten_message_text
        from gateway.session import SessionSource

        db = self.session_store._db_for_key(session_key)
        row = self._tip_row(session_key, session_id)
        if not row or not row.get("origin_json") or not self._may_use_session_of(
                SessionSource.from_dict(json.loads(row["origin_json"])), source):
            return ""
        lines, room = [], _HISTORY_CHARS
        for message in reversed(db.get_messages_as_conversation(
                row["id"], include_ancestors=True, include_compacted=True)):
            text = flatten_message_text(message.get("content")).strip()
            if message["role"] not in ("user", "assistant") or message.get("display_kind") or not text:
                continue
            if len(text) > _HISTORY_MESSAGE_CHARS:
                text = f"{text[:_HISTORY_MESSAGE_CHARS]} …"
            room -= len(text)
            if room < 0:
                break
            lines.append(f"{message['role']}: {text}")
        return "\n".join(reversed(lines))

    def _session_channel_prompt(self, channel_prompt: Optional[str], source: Any) -> Optional[str]:
        """The prompt of the session's own channel: its system prompt is the same for every message."""
        if not runs_elsewhere(source):
            return channel_prompt
        from gateway.platforms.base import resolve_channel_prompt

        home = home_source(source)
        return resolve_channel_prompt(
            self._intake_adapter_for(source).config.extra, home.chat_id, home.parent_chat_id)

    async def _detach_route(self, source: Any, session_key: str) -> None:
        """/new, /resume and /branch in a thread choose its session: later messages stay there."""
        from gateway.session import has_participant_session

        if has_participant_session(source):
            await self.async_session_store.set_session_metadata(session_key, _DETACHED, True)
