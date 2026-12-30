"""Per-turn usage of the main conversation model, for the gateway footer's speed and cache share.

Each successful request counts once: the usage its provider reported (before MoA folds advisor
tokens in) and the seconds of the attempt that succeeded. Billing, session counters and
``api_time`` keep their own accounting. Go twins: ``footerfmt.Usage`` and ``RequestClock``."""

from __future__ import annotations

import logging
import time
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from dataclasses import asdict, dataclass
from typing import Any, Callable, Optional

from agent.usage_pricing import cache_read_reported, normalize_usage

logger = logging.getLogger(__name__)


@dataclass
class TurnUsage:
    output_tokens: int = 0  # reasoning included
    # Whole successful requests, so the speed is request throughput with the first-token wait
    # included, not pure generation rate. Tools, failed attempts and backoff stay out.
    request_seconds: float = 0.0
    # Both sides of the cache share, over only the requests that reported a cache counter:
    # an unreported counter is unknown, not a miss.
    prompt_tokens: int = 0  # cached tokens included
    cache_read_tokens: Optional[int] = None  # None until a provider reports a cache counter
    context_tokens: Optional[int] = None  # MoA only: last prompt without the advisors' tokens


def reset_turn_usage(agent: Any) -> None:
    agent._turn_usage = TurnUsage()


def mark_request_start(agent: Any) -> float:
    """Stamp a physical request; an inner reconnect stamps again so only the last attempt counts."""
    agent._request_started_at = time.perf_counter()
    return agent._request_started_at


class RequestRetiredError(InterruptedError):
    """The request was cancelled, or its agent has moved to another session: it must not be sent."""


_model_send_owner = ContextVar("model_send_owner", default=None)


def model_send_scope(agent: Any, cancelled: Callable[[], bool]):
    # Capture before the worker starts, not after /stop or a session handoff.
    owner = getattr(agent, "_session_db", None), getattr(agent, "session_id", None), cancelled

    @contextmanager
    def bind():
        token = _model_send_owner.set(owner)
        try:
            yield
        finally:
            _model_send_owner.reset(token)

    return bind


def _raise_if_retired(agent: Any) -> None:
    owner = _model_send_owner.get()
    if owner is None:
        return
    owner_db, owner_id, cancelled = owner
    if (owner_db is not getattr(agent, "_session_db", None)
            or owner_id != getattr(agent, "session_id", None) or cancelled()):
        raise RequestRetiredError("Provider request no longer owns its session")


@dataclass(frozen=True)
class _LentPrefix:
    """The session whose cached prompt a detached fork sends again, and the route that reads that cache."""

    agent: Any
    db: Any
    session_id: Any
    route: tuple


def _route(agent: Any) -> tuple:
    return tuple(getattr(agent, name, None) for name in ("provider", "base_url", "model"))


def lend_prompt_prefix(agent: Any, fork: Any) -> None:
    """Let a same-model *fork*, which has no store of its own, keep the send time of *agent*'s session."""
    fork._lent_prefix = _LentPrefix(
        agent, getattr(agent, "_session_db", None), getattr(agent, "session_id", None), _route(fork))


def _prefix_owner(agent: Any) -> tuple:
    """``(agent, db, session id)`` of the session whose cached prompt *agent* sends; the db is None if none."""
    lent = getattr(agent, "_lent_prefix", None)
    if not isinstance(lent, _LentPrefix):
        return agent, getattr(agent, "_session_db", None), getattr(agent, "session_id", None)
    # A fallback route has another cache, and a compacted fork no longer sends the session's messages.
    compacted = getattr(getattr(agent, "context_compressor", None), "compression_count", 0)
    return lent.agent, None if compacted or _route(agent) != lent.route else lent.db, lent.session_id


def record_model_send(agent: Any) -> None:
    """Record a physical prompt send, including attempts that never return a reply, for the cold-cache trim.
    Only a retired request raises; a time that cannot be stored never holds the request back."""
    from agent.cold_cache_trim import trimming_enabled  # it imports auxiliary_client, which imports this module

    _raise_if_retired(agent)
    owner, db, session_id = _prefix_owner(agent)
    if db is None or not isinstance(session_id, str) or not session_id:
        return
    sent_at = time.time()
    if getattr(owner, "session_id", None) == session_id:  # a fork can outlive its parent's session
        owner._last_model_send = session_id, sent_at
    if not trimming_enabled(owner):
        return
    try:
        db.record_model_send(session_id, sent_at)
        owner._send_time_unstored = False
    except Exception as exc:
        known = getattr(owner, "_send_time_unstored", False)
        logger.log(logging.DEBUG if known else logging.WARNING,
                   "The send time of session %s could not be stored: %s", session_id, exc)
        owner._send_time_unstored = True
    _raise_if_retired(agent)  # it may have been cancelled during the write


def last_model_send_at(agent: Any) -> Optional[float]:
    """The newest known send of the agent's session: the stored one, or one that could not be stored."""
    stored = agent._session_db.last_model_send_at(agent.session_id)
    session_id, sent_at = getattr(agent, "_last_model_send", (None, None))
    if session_id != agent.session_id:
        return stored
    return sent_at if stored is None else max(stored, sent_at)


def request_stamper(agent: Any) -> Callable[[], None]:
    """Stamp now and return the re-stamp for this request's later sends. It goes inert once another
    request has stamped, so a worker abandoned by ``/stop`` cannot restart its successor's clock."""
    mine = mark_request_start(agent)
    context = copy_context()

    def restamp() -> None:
        nonlocal mine
        context.copy().run(record_model_send, agent)
        if agent._request_started_at == mine:
            mine = mark_request_start(agent)
    return restamp


def request_seconds(agent: Any) -> float:
    return time.perf_counter() - agent._request_started_at


def add_turn_usage(agent: Any, *, prompt_tokens: int, output_tokens: int = 0, seconds: float = 0.0,
                   cache_read_tokens: Optional[int] = None, context_tokens: Optional[int] = None) -> None:
    """Fold one request into the running turn; outside a turn nothing accumulates. Tokens and
    seconds count only as a pair, so a request missing either cannot skew the speed."""
    if not isinstance(turn := getattr(agent, "_turn_usage", None), TurnUsage):
        return
    turn.context_tokens = context_tokens
    if output_tokens > 0 and seconds > 0:
        turn.output_tokens += output_tokens
        turn.request_seconds += seconds
    if cache_read_tokens is not None:
        turn.prompt_tokens += prompt_tokens
        turn.cache_read_tokens = (turn.cache_read_tokens or 0) + cache_read_tokens


def note_request_usage(agent: Any, response: Any, seconds: float) -> None:
    """Count a successful response; one without usage changes nothing."""
    if raw := getattr(response, "usage", None):
        route = {"provider": agent.provider, "api_mode": agent.api_mode}
        usage = normalize_usage(raw, **route)
        add_turn_usage(
            agent, prompt_tokens=usage.prompt_tokens, output_tokens=usage.output_tokens, seconds=seconds,
            cache_read_tokens=usage.cache_read_tokens if cache_read_reported(raw, **route) else None,
            context_tokens=usage.prompt_tokens if agent.provider == "moa" else None)


def turn_usage_result(agent: Any) -> Optional[dict[str, Any]]:
    """The turn's sums for the result dict, or ``None`` when no request added to them."""
    turn = getattr(agent, "_turn_usage", None)
    return asdict(turn) if isinstance(turn, TurnUsage) and turn != TurnUsage() else None
