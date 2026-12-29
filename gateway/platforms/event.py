"""Inbound message event types shared by every gateway platform adapter.

A leaf module: adapters, helpers and the runner import it, so it must not import from
gateway.platforms.*.
"""

import logging
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Dict, List, Optional

from gateway.session import SessionSource

logger = logging.getLogger(__name__)


class MessageType(Enum):
    """Types of incoming messages."""
    TEXT = "text"
    LOCATION = "location"
    PHOTO = "photo"
    VIDEO = "video"
    AUDIO = "audio"
    VOICE = "voice"
    DOCUMENT = "document"
    STICKER = "sticker"
    COMMAND = "command"  # /command style


class ProcessingOutcome(Enum):
    """Result classification for message-processing lifecycle hooks."""
    SUCCESS = "success"
    FAILURE = "failure"
    CANCELLED = "cancelled"
    DEFERRED = "deferred"


@dataclass
class MessageEvent:
    """Incoming message from a platform — the normalized shape all adapters produce."""
    text: str
    message_type: MessageType = MessageType.TEXT
    # Author, mirrored from ``source`` for per-message prompt builders; None for non-IM sources.
    user_id: Optional[str] = None
    user_name: Optional[str] = None
    # None only in isolated unit tests; production always sets it. Typing it Optional
    # exposes ~60 unguarded ``.source.<attr>`` reads, so that is a separate change.
    source: SessionSource = None
    raw_message: Any = None
    message_id: Optional[str] = None
    # Delivery-ledger identity for the final send, when it differs from ``message_id``. A queued
    # (/queue) chain answers the LAST message of the chain, so its final send has to be ledgered
    # under that message's id. Keyed on the opening event's id instead, two chained turns carrying
    # the same text collide on one obligation id and the earlier turn's row is overwritten (a
    # refused first reply then reads as delivered). Reply routing is unaffected: the reply anchor
    # still comes from this event.
    ledger_message_id: Optional[str] = None
    # Media attachments: local file paths (for vision tool access)
    media_urls: List[str] = field(default_factory=list)
    media_types: List[str] = field(default_factory=list)
    # Per-attachment text-inlining contract; None = legacy "text/* already inlined into ``text``".
    media_text_inlined: List[Optional[bool]] = field(default_factory=list)
    reply_to_message_id: Optional[str] = None
    reply_to_text: Optional[str] = None  # Text of the replied-to message (for context injection)
    reply_to_author_id: Optional[str] = None
    reply_to_author_name: Optional[str] = None
    reply_to_is_own_message: bool = False  # True when the user replied to this bot/assistant's message
    # Structured interactive-prompt reply (relay only): {prompt_id, option_id, label?,
    # prompt_message_id?}; routed to the approval/slash-confirm/clarify resolvers BEFORE dispatch.
    prompt_response: Optional[Dict[str, Any]] = None
    # Auto-loaded skill(s) for topic/channel bindings; a single name or ordered list.
    auto_skill: Optional[str | list[str]] = None
    # Per-channel ephemeral system prompt; applied at API call time, never persisted to transcript.
    channel_prompt: Optional[str] = None
    # History-backfilled channel context (missed under require_mention); kept out of ``text`` so
    # run.py's sender-prefix logic sees only the trigger message.
    channel_context: Optional[str] = None
    # Set for synthetic events (e.g. background-process notifications) that must bypass user authorization.
    internal: bool = False
    # Free-form per-event metadata (e.g. ``whatsapp_from_owner=True``); plugins must ``.get()``.
    metadata: Dict[str, Any] = field(default_factory=dict)
    timestamp: datetime = field(default_factory=datetime.now)
    # May this event resolve gateway commands / control prompts? Proactive plugin events set False
    # so untrusted payload text stays conversational. Kept last for positional compat.
    allow_gateway_control: bool = True
    # The queue layer saw this platform message id before (FIFO
    # promotion/rescue of a duplicated id). The flag rides the surviving copy
    # so the model can tell a re-delivery from a fresh user message and answer it
    # once instead of per copy. Serialized in hub records (_EVENT_FIELDS).
    redelivered: bool = False
    # Set when this is the author's edit of an earlier message (see gateway/edit_rollback.py). It is a
    # request to roll the session back until ``edit_applied``, and an ordinary message from then on.
    edit_id: Optional[str] = None
    edit_applied: bool = False
    # Recovery brings it back after a restart: the edited message was never answered.
    edit_recovered: bool = False
    # The platform messages this event's text came from, as [message id, digest of what was typed, text].
    message_parts: List[List[str]] = field(default_factory=list)
    # Who wrote those messages when the sender did not: /retry repeats someone else's. "" is unknown.
    message_author: Optional[str] = None

    # Process-local admission receipt, never routing metadata or execution acknowledgement.
    _gateway_accepted: bool = field(default=False, init=False, repr=False, compare=False)
    # A queued/deferred handler result is not a delivered answer. Execution admission clears this.
    _gateway_processing_deferred: bool = field(default=False, init=False, repr=False, compare=False)
    # First in its session's queue when it was started: only an internal event may still go before it.
    _gateway_queue_head: bool = field(default=False, init=False, repr=False, compare=False)
    # Session key whose Goal Intent waits until this process, not another, is known to own the event.
    _goal_intent_held: Optional[str] = field(default=None, init=False, repr=False, compare=False)
    # (text, task) of this event's Goal Intent; a merged follow-up changes the text and is classified anew.
    _goal_intent_task: Any = field(default=None, init=False, repr=False, compare=False)
    # Process-local replay settlement hook: the owner of a durable record binds it before
    # enqueue; ``settle_replay_completion`` reports what became of the turn.
    _gateway_replay_completion: Any = field(default=None, init=False, repr=False, compare=False)
    # The owner took its record back, so another turn will carry it: this event must not run.
    _gateway_replay_returned: bool = field(default=False, init=False, repr=False, compare=False)
    # Original durable inbound ids absorbed by replay dedup/media merges. These move
    # with the completion callback so platform hooks can settle every accepted row.
    _gateway_replay_message_ids: List[str] = field(default_factory=list, init=False, repr=False, compare=False)
    # Adapter-proven incognito history bounds; process-local so replay fails closed.
    _incognito_context_bounded: bool = field(default=False, init=False, repr=False, compare=False)
    _incognito_reply_bounded: bool = field(default=False, init=False, repr=False, compare=False)
    # Run-owned final presentation snapshot; never deserialized from ingress metadata.
    _notification_reply_muted: Optional[bool] = field(default=None, init=False, repr=False, compare=False)
    # What the history looked like when the author was asked to confirm this edit (edit_rollback.Snapshot).
    _edit_confirmed: Any = field(default=None, init=False, repr=False, compare=False)

    def answers_prompts(self) -> bool:
        """Whether this may be the user's reply to a pending question; a background result never is."""
        return self.allow_gateway_control and not self.internal

    def is_command(self) -> bool:
        """Check if this is a command message (e.g., /new, /reset)."""
        return self.allow_gateway_control and (self.text or "").lstrip().startswith("/")

    def get_command(self) -> Optional[str]:
        """Extract command name if this is a command message."""
        if not self.is_command():
            return None
        raw = (self.text or "").lstrip().split(maxsplit=1)[0][1:].lower().split("@", 1)[0]
        # Reject file paths: valid command names never contain /
        return None if "/" in raw else raw

    def get_command_args(self) -> str:
        """Get the arguments after a command."""
        if not self.is_command():
            return self.text
        parts = (self.text or "").lstrip().split(maxsplit=1)
        args = parts[1] if len(parts) > 1 else ""
        # iOS auto-corrects -- to — (em dash) and - to – (en dash)
        return args.replace("\u2014\u2014", "--").replace("\u2014", "--").replace("\u2013", "-")


def transfer_replay_completion(
    consumer: MessageEvent, incoming: MessageEvent
) -> MessageEvent:
    """Move replay settlement to the queued event that will actually run.

    Dedup and media merges keep an older event object. Each durable record still
    needs its own callback, so two replay owners on one consumer are chained in
    arrival order. Their original inbound ids move with them, including ids from
    earlier merges. The finally keeps one faulty callback from suppressing the
    other record's settlement; the processing boundary logs the failure.
    """
    callback = getattr(incoming, "_gateway_replay_completion", None)
    if consumer is incoming or not callable(callback):
        return consumer
    aliases = list(getattr(consumer, "_gateway_replay_message_ids", ()))
    absorbed_ids = [
        *getattr(incoming, "_gateway_replay_message_ids", ()),
        inbound_platform_message_id(incoming),
    ]
    for absorbed_id in absorbed_ids:
        if absorbed_id:
            alias = str(absorbed_id)
            if alias not in aliases:
                aliases.append(alias)
    consumer._gateway_replay_message_ids = aliases
    incoming._gateway_replay_message_ids = []
    existing = getattr(consumer, "_gateway_replay_completion", None)
    if existing is callback:
        combined = existing
    elif callable(existing):
        def combined(outcome, previous=existing, following=callback):
            try:
                previous(outcome)
            finally:
                following(outcome)
        combined.needs_turn = awaits_turn(consumer) or awaits_turn(incoming)
    else:
        combined = callback
    consumer._gateway_replay_completion = combined
    incoming._gateway_replay_completion = None
    return consumer


def settle_replay_completion(event: Optional[MessageEvent], outcome: ProcessingOutcome) -> bool:
    """Report the event's outcome to its replay owner, once: the first caller wins.
    False means the owner already took the record back, so this event must not run."""
    callback = getattr(event, "_gateway_replay_completion", None)
    if not callable(callback):
        return not getattr(event, "_gateway_replay_returned", False)
    event._gateway_replay_returned = outcome is not ProcessingOutcome.SUCCESS
    event._gateway_replay_completion = None
    try:
        return callback(outcome) is not False
    except Exception:
        # A failed settlement must not replace the turn's real outcome: a later replay resumes the claim.
        logger.error("Replay completion failed", exc_info=True)
        return True


def claim_turn(event: Optional[MessageEvent]) -> bool:
    """Ask whether the event may still run before its text leaves for an agent that can turn it down.
    False is a refusal, as from ``settle_replay_completion``, which still has to report the outcome."""
    callback = getattr(event, "_gateway_replay_completion", None)
    if callback is None:
        return not getattr(event, "_gateway_replay_returned", False)
    claim = getattr(callback, "claim", None)
    return claim() if callable(claim) else True


def awaits_turn(event: Optional[MessageEvent]) -> bool:
    """Whether the event carries a background result that no turn has received yet."""
    return getattr(getattr(event, "_gateway_replay_completion", None), "needs_turn", None) is True


def needs_idle_chat(event: Optional[MessageEvent]) -> bool:
    """Whether the event may only start a turn in an idle chat. Its owner offers it again later, so it
    is never queued, merged or handed to another gateway, where a refusal could not stop its turn."""
    return getattr(getattr(event, "_gateway_replay_completion", None), "idle_only", None) is True


def is_pending_edit(event: MessageEvent) -> bool:
    """Whether the event asks for a rollback; it must never run as a message before that has happened."""
    return isinstance(getattr(event, "edit_id", None), str) and event.edit_applied is not True


def settle_finished_event(event: Optional[MessageEvent], outcome: ProcessingOutcome) -> None:
    """Settle an event whose processing is over. The launch of a turn settles the result it
    receives, so one still waiting here reached none, whatever the handler returned."""
    if outcome is ProcessingOutcome.SUCCESS and awaits_turn(event):
        outcome = ProcessingOutcome.DEFERRED
    settle_replay_completion(event, outcome)


def inbound_platform_message_id(event: MessageEvent) -> Optional[str]:
    """Return the durable inbound platform id for dedupe/recovery, if any.

    Synthetic startup-resume turns carry ``ledger_message_id`` (not ``message_id``)
    so transcript dedupe does not treat the resume as a duplicate user row.
    Internal events that only borrow ``message_id`` as a reply anchor (loop
    wakeups, etc.) intentionally return None here.
    """
    if getattr(event, "internal", False):
        ledger = getattr(event, "ledger_message_id", None)
        return str(ledger) if ledger else None
    if getattr(event, "message_id", None):
        return str(event.message_id)
    ledger = getattr(event, "ledger_message_id", None)
    return str(ledger) if ledger else None
