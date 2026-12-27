"""Shared Discord transport hub.

The hub is the only process that creates a discord.py client.  Hermes gateway
processes attach over a same-user Unix socket; the routing table below keeps a
busy session on its original generation while newly arriving sessions move to
the newest attached generation.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import hashlib
import inspect
import json
import logging
import os
import socket
import struct
import sys
import tempfile
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, Optional
import psutil

from agent.async_utils import consume_detached_task_result
from gateway.generations import (
    AttachedGeneration,
    RoutingState,
    handoff_eligible,
    register_decision,
    route_choice,
)
from gateway.generations_receipts import (
    DeliveryLedger, OfferLedger, completion_offer, event_identity,
)
from hermes_constants import get_default_hermes_root

logger = logging.getLogger(__name__)

Delivery = Callable[[str, Dict[str, Any]], Awaitable[None]]

# Delivery provenance retained per session; far above any drain queue depth,
# so only long-served deliveries that can no longer be handed back — or whose
# ambiguous write can no longer be receipt-confirmed — age out (fail closed
# to retain-and-replay, never to silent loss).
_LEDGER_CAPACITY_PER_SESSION = 1024


def _pid_gone(pid: Optional[int]) -> bool:
    """True only when the PID provably no longer exists (unknown counts as alive)."""
    if not pid or pid <= 0:
        return False
    try:
        process = psutil.Process(pid)
    except psutil.NoSuchProcess:
        return True
    except psutil.Error:
        return False
    try:
        return process.status() == psutil.STATUS_ZOMBIE
    except psutil.Error:
        return False


class DiscordSessionRouter:
    """Route each session to exactly one live Hermes generation.

    Ownership is claimed on first delivery, not on attach.  Attaching a new
    generation therefore changes only unowned sessions.  A disconnected owner
    is no longer live, so its next event moves to the current generation; with
    no usable generation the complete event is retained for explicit replay.
    """

    def __init__(self, *, transport: str = "Discord",
                 version_field: str = "_discord_hub_version") -> None:
        self._clients: "OrderedDict[str, Delivery]" = OrderedDict()
        self._client_pids: Dict[str, int] = {}
        self._owners: Dict[str, str] = {}
        self._versions: Dict[str, int] = {}
        self._current: Optional[str] = None
        self._handoff_consumed: Dict[str, Dict[tuple, str]] = {}
        # session → version → stamped delivery attempt (recipient, event
        # identity, receipt state): the provenance a per-event handoff must
        # match AND the record a delivery receipt resolves an ambiguous write
        # against. Stamped BEFORE the socket write (see _route_locked).
        self._ledger = DeliveryLedger(max_per_session=_LEDGER_CAPACITY_PER_SESSION)
        self._undelivered: list[Dict[str, Any]] = []
        self._store_path: Optional[Path] = None
        self._lock = asyncio.Lock()
        # Strong references to router-owned work whose caller was cancelled.
        self._owned_tasks: set[asyncio.Future] = set()
        self._transport = transport
        # (session, generation) → handoff refusals already logged since its last accepted one.
        self._refusals: Dict[tuple[str, str], set[str]] = {}
        self._offers = OfferLedger(_LEDGER_CAPACITY_PER_SESSION)
        self._version_field = version_field
        self._handoff_field = f"{version_field}_handoffs"

    @property
    def current_generation(self) -> Optional[str]:
        return self._current

    @property
    def undelivered(self) -> list[Dict[str, Any]]:
        return list(self._undelivered)

    def bind_store(self, path: Path) -> None:
        """Mirror held events to *path* so a hub restart replays them on attach."""
        if self._store_path is not None:
            return
        self._store_path = Path(path)
        try:
            rows = json.loads(self._store_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            rows = []
        if isinstance(rows, list):
            self._undelivered[:0] = [row for row in rows if isinstance(row, dict)]
            for row in self._undelivered:
                self._take_offer(str(row.get("session_key") or ""), row, "")
        self._save_undelivered()

    def _save_undelivered(self) -> None:
        path = self._store_path
        if path is None:
            return
        try:
            if not self._undelivered:
                path.unlink(missing_ok=True)
                return
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(self._undelivered, handle, separators=(",", ":"))
            os.replace(tmp, path)
        except (OSError, TypeError, ValueError):
            logger.warning("%s hub could not persist held events", self._transport, exc_info=True)

    def _hold(self, session_key: str, record: Dict[str, Any]) -> None:
        self._take_offer(session_key, record, "")
        if not any(kept is record for kept in self._undelivered):  # a failed replay keeps its place
            self._undelivered.append(record)
            self._save_undelivered()

    def _take_offer(self, session_key: str, record: Dict[str, Any], holder: str) -> None:
        offer = completion_offer(session_key, record)
        if offer is not None:
            self._offers.take(offer, holder)

    def owners_snapshot(self) -> Dict[str, str]:
        """Copy of the session-key → generation ownership map (diagnostics)."""
        return dict(self._owners)

    def owner_for(self, session_key: str) -> Optional[str]:
        return self._owners.get(session_key)

    def attach(self, generation_id: str, delivery: Delivery, *,
               gateway_pid: Optional[int] = None) -> None:
        if not generation_id or not callable(delivery):
            raise ValueError("a generation id and delivery callback are required")
        self._clients.pop(generation_id, None)
        self._clients[generation_id] = delivery
        if gateway_pid is None:
            self._client_pids.pop(generation_id, None)
        else:
            self._client_pids[generation_id] = int(gateway_pid)
        self._current = generation_id

    def detach(self, generation_id: str) -> None:
        self._clients.pop(generation_id, None)
        self._client_pids.pop(generation_id, None)
        if self._current == generation_id:
            self._current = next(reversed(self._clients), None) if self._clients else None
        for key in [key for key in self._refusals if key[1] == generation_id]:
            del self._refusals[key]

    def unregister(self, session_key: str, generation_id: str, version: Optional[int] = None) -> bool:
        if self._owners.get(session_key) != generation_id:
            return False
        if version is not None and self._versions.get(session_key) != version:
            return False
        # Release ownership ONLY. The version counter and the consumed-handoff
        # ledger must outlive every owner's cleanup: a still-draining
        # predecessor can hand off a queued event — or retry a handoff whose
        # ack was lost — after the successor's idle session unregistered, and
        # deleting either piece would refuse that handoff forever or re-route
        # an already-consumed event. Ownership alone gates where NEW events
        # route, so retaining the counter changes nothing for fresh traffic.
        del self._owners[session_key]
        return True

    async def register(self, session_key: str, generation_id: str,
                       event_id: Optional[str] = None) -> Dict[str, Any]:
        """Claim a locally-started turn without serializing away its in-memory callbacks.

        ``event_id`` is the client's own name for the event behind the turn. The claim then
        counts as that event's delivery, so the client can hand it back like one the hub sent.
        """
        if not session_key:
            raise ValueError("session_key is required")
        async with self._lock:
            owner = self._owners.get(session_key)
            if not register_decision(self._routing_state(), session_key, generation_id):
                return {"owner": owner, "version": None}
            version = self._versions.get(session_key, 0) + 1
            self._versions[session_key] = version
            self._owners[session_key] = generation_id
            claim: Dict[str, Any] = {"owner": generation_id, "version": version}
            if event_id:
                self._ledger.record(session_key, version, generation_id, ("hub_event_id", str(event_id)))
                claim["event_version"] = version
            return claim

    def _routing_state(self) -> RoutingState:
        """Snapshot of the router state the canonical routing core sees."""
        return RoutingState(
            attached=tuple(
                AttachedGeneration(generation_id, self._client_pids.get(generation_id, 0))
                for generation_id in self._clients
            ),
            owners=dict(self._owners),
        )

    async def _route_locked(self, session_key: str, record: Dict[str, Any], *,
                            excluded: frozenset[str] = frozenset(),
                            target_pid: Optional[int] = None) -> Optional[str]:
        owner = self._owners.get(session_key)
        generation = route_choice(
            self._routing_state(), session_key,
            excluded=excluded, target_pid=target_pid,
        )
        if generation is None:
            self._hold(session_key, record)
            logger.warning(
                "%s hub retained an event for %s: no eligible Hermes client is attached",
                self._transport, session_key,
            )
            return None
        # Restart-resume signal: the session previously ran on a DIFFERENT
        # generation (detached predecessor or overlap handoff to a successor),
        # so this turn resumes on a new gateway instance. Rides the delivery
        # record once, on the owner-change turn only; downstream it becomes an
        # ephemeral turn note, never stored history.
        previous_owner = owner if owner is not None and owner != generation else None
        try:
            version = self._versions.get(session_key, 0) + 1
            self._versions[session_key] = version
            delivered_record = dict(record)
            delivered_record[self._version_field] = version
            if previous_owner is not None:
                delivered_record["_hub_generation_changed"] = True
                delivered_record["_hub_previous_generation"] = previous_owner
                delivered_record["_hub_previous_pid"] = self._client_pids.get(previous_owner)
            # Stamp BEFORE the write: a failed write or a drain cancelled
            # after the bytes left is ambiguous — the frame may already have
            # reached the generation. The ledger entry is what a later
            # delivery receipt (or a handback of the ambiguous copy)
            # resolves against.
            self._ledger.record(
                session_key, version, generation, event_identity(record))
            await self._clients[generation](session_key, delivered_record)
        except (Exception, asyncio.CancelledError) as exc:
            # A gateway that was SIGKILLed cannot have received anything. Its
            # socket write fails before the server notices EOF, so drop that
            # generation now and route to a live one instead of parking the
            # event until some later attach replays it.
            dead_pid = self._client_pids.get(generation)
            if isinstance(exc, (ConnectionError, OSError)) and _pid_gone(dead_pid):
                logger.warning(
                    "%s hub dropped generation %s (gateway PID %s is gone) and is rerouting %s",
                    self._transport, generation, dead_pid, session_key,
                )
                self.detach(generation)
                return await self._route_locked(
                    session_key, record, excluded=excluded | {generation},
                )
            # Do not send a possibly-received event to a second generation.
            # Cancellation is the same ambiguity: callers are shielded (see
            # _router_owned), so the callback itself or loop teardown stopped
            # it at an unknown point — possibly after its bytes were written.
            # Swallowing it keeps the outcome "delivered or retained".
            self._hold(session_key, record)
            logger.exception("%s hub retained an event for %s after delivery failed", self._transport, session_key)
            return None
        self._owners[session_key] = generation
        self._take_offer(session_key, record, generation)
        return generation

    async def _route_once(self, session_key: str, record: Dict[str, Any], **choice: Any) -> Optional[str]:
        """Route a turn its client started itself, once per background completion.

        A client whose answer was lost offers the completion again, as a new event. The copy the
        hub took stands while the hub retains it or its receiver is attached (``OfferLedger``).
        """
        offer = completion_offer(session_key, record)
        holder = self._offers.holder(offer, self._clients) if offer is not None else None
        if holder is not None:
            return holder
        return await self._route_locked(session_key, record, **choice)

    async def route(self, session_key: str, record: Dict[str, Any]) -> Optional[str]:
        if not session_key:
            raise ValueError("session_key is required")
        excluded = frozenset(str(item) for item in record.get(self._handoff_field) or [])

        async def locked() -> Optional[str]:
            async with self._lock:
                return await self._route_once(session_key, record, excluded=excluded)
        return await self._router_owned(locked())

    def _router_owned(self, work: Awaitable[Any]) -> Awaitable[Any]:
        """Run routing — lock wait, delivery, outcome bookkeeping — to completion.

        A cancelled caller (RPC handler, inbound adapter task) only stops
        waiting; the work it started still delivers or retains the event and
        records that outcome, so a retry never acknowledges a half-done route.
        """
        task = asyncio.ensure_future(work)
        self._owned_tasks.add(task)
        task.add_done_callback(self._owned_tasks.discard)
        task.add_done_callback(consume_detached_task_result)
        return asyncio.shield(task)

    def _issued_matches(self, session_key: str, event_version: int,
                        generation_id: str, record: Dict[str, Any]) -> bool:
        """Was ``event_version`` delivered to ``generation_id`` carrying this message?"""
        entry = self._ledger.get(session_key, event_version)
        if entry is None or entry.recipient != generation_id:
            return False
        event = record.get("event")
        event = event if isinstance(event, dict) else {}
        # Compare on the DELIVERY's identity kind: the client's full
        # re-serialization may add a message id the sparse delivery lacked.
        return str(event.get(entry.kind) or "") == entry.value

    def _legacy_event_version(self, session_key: str, generation_id: str, version: int,
                              record: Dict[str, Any],
                              current: Optional[int]) -> tuple[bool, Optional[int]]:
        """Resolve a legacy (no ``event_version``) handoff to its delivery's stamp.

        Old clients send only their cached session version, which falls
        behind the moment their own first handoff advances the session. The
        hub still knows what it delivered: a record whose platform message id
        was issued to exactly this generation (and not yet handed back), or
        whose identical event this generation already handed off, resolves to
        that version and takes the stamped admission path — routed once,
        retries acknowledged through the consumed ledger. Text alone never
        resolves (identical-text deliveries are indistinguishable), so such
        records, unknown ids and ambiguous matches keep the equality fence.
        Returns ``(admissible, event_version)``; ``None`` means equality fence.
        """
        if current is None or not 0 < version <= current:
            return False, None
        identity = event_identity(record)
        if identity[0] == "text":
            return True, None
        fingerprint = self._handoff_fingerprint(record)
        matches = [
            (recipient, consumed_version)
            for (recipient, consumed_version), consumed_fingerprint
            in self._handoff_consumed.get(session_key, {}).items()
            if consumed_fingerprint == fingerprint
        ] + [
            (recipient, issued_version)
            for issued_version, recipient
            in self._ledger.find_identity(session_key, identity)
        ]
        owned = [stamp for recipient, stamp in matches if recipient == generation_id]
        if len(owned) == 1:
            # A cache older than the delivery it presents is a conflict.
            return owned[0] <= version, owned[0]
        if not owned and matches:
            # Issued to (or handed back by) another generation: a sibling's
            # record is not provenance, whatever cache it presents.
            return False, None
        return True, None

    def _handoff_fingerprint(self, record: Dict[str, Any]) -> str:
        """Stable identity of the handed-off event across client re-serialization.

        The client re-flattens the event on every handoff attempt, so the
        volatile envelope field it regenerates (the queue timestamp) and the
        hub's own stamps (version, handoff trail) are excluded; everything
        that identifies the ORIGINAL delivery — source, event payload,
        timestamps — stays in. A retry of the same event fingerprints
        identically; a different record reusing its token does not.
        """
        stable = {
            key: value for key, value in record.items()
            if key not in ("queued_at", self._handoff_field, self._version_field)
        }
        return hashlib.sha256(
            json.dumps(stable, sort_keys=True, separators=(",", ":"),
                       default=str).encode("utf-8")
        ).hexdigest()

    async def handoff(self, session_key: str, generation_id: str,
                      version: int, record: Dict[str, Any], *,
                      target_pid: Optional[int] = None,
                      event_version: Optional[int] = None) -> bool:
        """Return an admitted event to the hub without revisiting a generation.

        ``event_version`` is the hub version stamped on THIS event's original
        delivery; clients from before the stale-version fix omit it and send
        only ``version`` (their latest cached session version). Such a record
        is resolved to its delivery's stamp by unique platform message id and
        recipient (``_legacy_event_version``); anything unresolvable keeps
        the plain equality fence, which refuses a stale cache. Fenced on the
        per-event version instead, a predecessor whose cache fell behind —
        the successor owns and advanced the session, including via the
        predecessor's own earlier handoffs — re-admits its unserved event:
        it is routed once under the lock, and the (generation, event_version)
        token is remembered WITH the event's fingerprint, so a retried
        handoff of the SAME event (its ack was lost) is acknowledged without
        a duplicate delivery while a different record reusing the token is a
        conflict and refuses. An ``event_version`` the hub never issued
        conflict, not staleness, and still refuses rather than overwriting
        the newer session. Non-positive versions are never issued by the hub
        and refuse before any token acknowledgement or routing.
        """
        if not session_key:
            raise ValueError("session_key is required")
        visited = list(dict.fromkeys([
            *(str(item) for item in record.get(self._handoff_field) or []),
            generation_id,
        ]))
        handed_record = dict(record)
        handed_record[self._handoff_field] = visited
        return await self._router_owned(self._handoff_fenced(
            session_key, generation_id, version, record, handed_record, visited,
            target_pid=target_pid, event_version=event_version,
        ))

    def _refuse_handoff(self, session_key: str, generation_id: str, reason: str) -> bool:
        """Log why a handoff is refused, once: a draining client asks again every second."""
        logged = self._refusals.setdefault((session_key, generation_id), set())
        if reason not in logged:
            logged.add(reason)
            logger.warning("%s hub refused to take %s over from generation %s: %s",
                           self._transport, session_key, generation_id, reason)
        return False

    async def _handoff_fenced(self, session_key: str, generation_id: str,
                              version: int, record: Dict[str, Any],
                              handed_record: Dict[str, Any], visited: list[str], *,
                              target_pid: Optional[int],
                              event_version: Optional[int]) -> bool:
        refuse = functools.partial(self._refuse_handoff, session_key, generation_id)
        async with self._lock:
            current = self._versions.get(session_key)
            if event_version is None:
                admissible, event_version = self._legacy_event_version(
                    session_key, generation_id, version, record, current,
                )
                if not admissible:
                    return refuse(f"no delivery to it matches the event at version {version} of {current}")
            if event_version is not None:
                event_version = int(event_version)
                if event_version <= 0:
                    # The hub stamps versions from 1; a non-positive
                    # event_version was never issued. Refuse it before the
                    # retry-token ack so it neither acknowledges nor routes,
                    # and never enters the consumed ledger.
                    return refuse("the hub never issued this version")
                token = (generation_id, event_version)
                fingerprint = self._handoff_fingerprint(record)
                consumed = self._handoff_consumed.get(session_key, {})
                if token in consumed:
                    # Routed already; the ack never reached the client.
                    # Acknowledge only the identical original event — a
                    # different record reusing the token is a conflict.
                    return consumed[token] == fingerprint or refuse(
                        "the version was already used to hand over a different event")
                if current is None or current < event_version:
                    return refuse("the hub never issued this version")
                # Only the generation the hub delivered this version to may
                # hand it back, and only for the message it carried: a sibling
                # replaying another generation's stamp, a register-only
                # version, or a different message under a real stamp would
                # otherwise route a second copy of an event already in flight.
                if not self._issued_matches(session_key, event_version, generation_id, record):
                    return refuse("the version was not issued to this generation for this event")
            elif current != version:
                return refuse(f"the client's version {version} is not the session's {current}")
            if target_pid is not None and not handoff_eligible(
                self._routing_state(), visited=visited, target_pid=target_pid,
            ):
                return refuse(f"gateway {target_pid} cannot take it")
            route = self._route_locked
            if event_version is not None:
                # A handback proves the client received this delivery. If the
                # original socket write failed ambiguously and the hub retained
                # a copy, that copy must not replay beside the routed handoff.
                # Purge BEFORE the route below: a copy the route itself retains
                # (no eligible generation) is THIS event's one live copy. The
                # purge keys on the hub-stamped identity, not the client's
                # re-serialization (which may add an id the delivery lacked).
                entry = self._ledger.get(session_key, event_version)
                if entry is not None:
                    self._purge_retained(session_key, (entry.kind, entry.value))
                    if entry.kind == "hub_event_id":
                        route = self._route_once
            # None means the hub retained the record after a delivery failure or
            # with no eligible generation; either way the caller must not queue it.
            await route(
                session_key, handed_record, excluded=frozenset(visited),
                target_pid=target_pid,
            )
            if event_version is not None:
                # Consumed only once the event is delivered or retained (the
                # lock keeps retries out until then); retries now ack through
                # the consumed ledger above.
                self._handoff_consumed.setdefault(session_key, {})[token] = fingerprint
                self._ledger.consume(session_key, event_version)
            self._refusals.pop((session_key, generation_id), None)
            return True

    async def replay_undelivered(self) -> int:
        """Route every retained record again after an attach.

        A record leaves the store only once a generation took it, so a replay that fails, is
        cancelled or dies with the hub keeps it. The hub's own record is no repeated offer.
        """
        async def again(record: Dict[str, Any], key: str) -> bool:
            async with self._lock:
                if not any(kept is record for kept in self._undelivered):
                    return False  # a receipt or another replay settled it meanwhile
                excluded = frozenset(str(item) for item in record.get(self._handoff_field) or [])
                if await self._route_locked(key, record, excluded=excluded) is None:
                    return False
                self._undelivered = [kept for kept in self._undelivered if kept is not record]
                self._save_undelivered()
                return True

        delivered = 0
        for record in list(self._undelivered):
            key = str(record.get("session_key") or "")
            if key and await self._router_owned(again(record, key)):
                delivered += 1
        return delivered

    def _purge_retained(self, session_key: str, identity: tuple[str, str]) -> Optional[Dict[str, Any]]:
        """Drop and return the oldest retained copy of a delivery proven received.

        One copy per proof: two retained copies of the same event identity
        are two ambiguous writes, and a single receipt (or handback)
        confirms only one of them.
        """
        for index, retained in enumerate(self._undelivered):
            if str(retained.get("session_key") or "") != session_key:
                continue
            if event_identity(retained) != identity:
                continue
            del self._undelivered[index]
            self._save_undelivered()
            return retained
        return None

    async def confirm_delivery(self, session_key: str, generation_id: str,
                               version: int) -> bool:
        """Validate a client's delivery receipt and drop the copy it replaces.

        The hub's own result of a socket write is ambiguous exactly when
        the write or the drain failed: the frame may already have reached
        the generation, which then processed the event while the hub
        retained a copy for replay. A receipt resolves the ambiguity — the
        generation took responsibility for this stamped delivery — so the
        retained copy must not be admitted again. Only the generation the
        stamp was issued to can confirm it, only once, and only while the
        stamp is still on the ledger: an unknown delivery id is never
        proof of ownership, a replayed or foreign receipt changes nothing,
        and a stamp already consumed by a handoff confirms nothing (the
        handoff itself already purged the copy). Router-owned like route
        and handoff: a caller cancelled mid-RPC still completes the purge.
        """
        async def locked() -> bool:
            async with self._lock:
                entry, newly = self._ledger.confirm(session_key, version, generation_id)
                if newly and entry is not None:
                    retained = self._purge_retained(session_key, entry.identity)
                    if retained is not None:
                        self._take_offer(session_key, retained, generation_id)
                return newly
        return await self._router_owned(locked())


# Tightest AF_UNIX bind limit on supported platforms: macOS's sun_path holds
# 104 bytes including the NUL terminator (Linux allows 108), so a path of at
# most 103 bytes binds everywhere.
_MAX_UNIX_SOCKET_PATH = 103


def default_socket_path() -> Path:
    """One installation-wide endpoint, shared by every profile and generation.

    Prefers ``<hermes root>/gateway/discord-hub.sock``. Long hermes roots (CI
    runners, deep custom HERMES_HOMEs) can push that past the AF_UNIX
    ``sun_path`` limit, where every bind fails with ``OSError: AF_UNIX path
    too long``. Then the endpoint moves into a deterministic hashed directory
    under the process temp dir (``tempfile.gettempdir()``; Hermes sets TMPDIR)
    — hashed on the hermes root, so every profile and generation still
    converges on the one shared endpoint, and the hub's 0o700 parent-dir
    chmod lands on a directory this installation owns, never the shared
    temp root. Hermes points TMPDIR at ``<root>/cache/scratch``, so a deep
    root makes the temp-dir candidate just as long; in that case the hashed
    directory anchors at the literal ``/tmp`` instead (same pattern as
    ``gateway.control_socket._fallback_socket_path``).
    """
    root = get_default_hermes_root()
    candidate = root / "gateway" / "discord-hub.sock"
    if len(str(candidate).encode("utf-8")) <= _MAX_UNIX_SOCKET_PATH:
        return candidate
    digest = hashlib.sha256(str(root).encode("utf-8")).hexdigest()[:16]
    candidates = [
        Path(tempfile.gettempdir()) / f"hermes-discord-hub-{digest}" / "discord-hub.sock",
        Path("/tmp") / f"hermes-discord-hub-{digest}" / "discord-hub.sock",  # no-tmp: ok — AF_UNIX 104-byte path limit needs the short /tmp candidate
    ]
    return next((c for c in candidates if len(str(c).encode("utf-8")) <= _MAX_UNIX_SOCKET_PATH), candidates[0])


def _token_key(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


_SYNC_RPC_METHODS = frozenset({
    "get_bot_display_name",
    "resolved_allowlist_user_ids",
    "prefers_fresh_final_streaming",
    "format_tool_preview",
    "claim_startup_resume_inbound",
})
_MATRIX_SYNC_RPC_METHODS = frozenset({"get_diagnostics"})
# Dispatched as tasks: they call out to Discord/Matrix and may block on rate limits.
_CONCURRENT_RPC_METHODS = frozenset({"rpc", "sync_rpc", "spawn_gateway", "generation_control"})
_PICKER_CALLBACK_KWARGS = {
    "send_model_picker": "on_model_selected",
    "send_choice_picker": "on_choice_selected",
}
_PROCESSING_REACTION_EMOJI = "👀"
# One gateway generation may react on many messages; cap matches the spirit of _raw_messages
# (4096) but per-generation sets are dropped wholesale on detach, so this only bounds a
# long-lived single attachment against pathological RPC volume.
_MAX_TRACKED_PROCESSING_REACTIONS = 4096
_ADAPTER_DISCONNECT_TIMEOUT_SECONDS = 5.0


def _reaction_http_route(self_id: Optional[int], method: str, emoji: Any,
                         channel_id: int, message_id: int,
                         member_id: Optional[int] = None) -> tuple:
    """Select the discord.HTTPClient route and ordered arguments for a reaction RPC.

    Mirrors discord.Message.add_reaction / remove_reaction (discord.py 2.7.1) —
    including convert_emoji_reaction and the member.id == state.self_id
    own-reaction comparison — so the hub can issue the call on the adapter's
    CURRENT client session instead of the cached message's ``_state.http``,
    which is the closed session of the pre-reconnect client.
    """
    from discord.message import convert_emoji_reaction

    converted = convert_emoji_reaction(emoji)
    if method == "add_reaction":
        return ("add_reaction", (channel_id, message_id, converted))
    if member_id == self_id:
        return ("remove_own_reaction", (channel_id, message_id, converted))
    return ("remove_reaction", (channel_id, message_id, converted, member_id))



def _send_result_dict(result: Any) -> Dict[str, Any]:
    if isinstance(result, dict):
        return result
    if result is None or isinstance(result, (bool, str, int, float)):
        return {"value": result}
    if isinstance(result, (set, frozenset)):
        return {"value": list(result)}
    if hasattr(result, "__dataclass_fields__"):
        from dataclasses import asdict
        return asdict(result)
    return {"value": result}


@dataclass
class _Client:
    generation_id: str
    reader: asyncio.StreamReader
    writer: asyncio.StreamWriter
    write_lock: asyncio.Lock
    controls: Dict[str, asyncio.Future]
    token_key: str = ""
    platform: str = "discord"
    router: Optional[DiscordSessionRouter] = None
    processing_reactions: "OrderedDict[str, None]" = field(default_factory=OrderedDict)
    gateway_pid: int = 0
    peer_pid: Optional[int] = None
    overlap_claim: Optional[Dict[str, Any]] = None  # what it said when it attached as a successor

    async def deliver(self, session_key: str, record: Dict[str, Any]) -> None:
        await self.send({"type": "event", "session_key": session_key, "record": record})

    async def send(self, payload: Dict[str, Any]) -> None:
        async with self.write_lock:
            self.writer.write((json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8"))
            await self.writer.drain()


def _socket_peer_pid(writer: asyncio.StreamWriter) -> Optional[int]:
    peercred = writer.get_extra_info("peercred")
    if peercred:
        return int(peercred[0])
    raw_socket = writer.get_extra_info("socket")
    return None if raw_socket is None else peer_pid(raw_socket)


# macOS <sys/un.h>, which the socket module does not export.
_SOL_LOCAL, _LOCAL_PEERPID = 0, 0x002


def peer_pid(connection: Any) -> Optional[int]:
    """The process at the other end of a unix socket, or None where that is not reported."""
    if sys.platform == "darwin":
        level, option, layout = _SOL_LOCAL, _LOCAL_PEERPID, "i"
    elif hasattr(socket, "SO_PEERCRED"):
        level, option, layout = socket.SOL_SOCKET, socket.SO_PEERCRED, "3i"
    else:
        return None
    try:
        return struct.unpack(layout, connection.getsockopt(level, option, struct.calcsize(layout)))[0]
    except (OSError, struct.error):
        return None


class DiscordHubServer:
    """Host shared Discord, Matrix, and browser sidebar transports."""

    def __init__(self, socket_path: Optional[Path] = None, *, build_sha: Optional[str] = None) -> None:
        from gateway.overlap_registry import OverlapSuccessorRegistry
        from plugins.platforms.matrix.hub import MatrixHub

        self.socket_path = Path(socket_path or default_socket_path())
        self.build_sha = build_sha
        self.router = DiscordSessionRouter()
        self._rpc_tasks: set[asyncio.Task] = set()
        self._routers: Dict[str, DiscordSessionRouter] = {}
        self._server: Optional[asyncio.AbstractServer] = None
        self._clients: Dict[str, _Client] = {}
        self._adapters: Dict[str, Any] = {}
        self._adapter_tokens: Dict[str, str] = {}
        self._adapter_locks: Dict[str, asyncio.Lock] = {}
        self._adapter_profiles: Dict[str, set[str]] = {}
        self._adapter_routes: Dict[str, list] = {}
        self._raw_messages: "OrderedDict[str, Any]" = OrderedDict()
        self._successors = OverlapSuccessorRegistry(
            state_path=self.socket_path.parent / "hub-overlap-successors.json")
        self.matrix = MatrixHub(self)
        from plugins.platforms.browser_sidebar.hub import BrowserSidebarHub
        self.browser_sidebar = BrowserSidebarHub()
        self._stopping = False

    def _router_for(self, token_key: str) -> DiscordSessionRouter:
        router = self._routers.get(token_key)
        if router is None:
            # Keep the first router as the single-token/test convenience API.
            router = self.router if not self._routers else DiscordSessionRouter()
            self._routers[token_key] = router
            bind = getattr(router, "bind_store", None)
            if callable(bind):
                bind(self.socket_path.parent / f"hub-undelivered-discord-{token_key[:16]}.json")
        return router

    async def start(self) -> None:
        self.socket_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.socket_path.parent.chmod(0o700)
        if self.socket_path.exists():
            # Never unlink a live hub's endpoint during a competing start.
            try:
                reader, writer = await asyncio.open_unix_connection(str(self.socket_path))
            except (ConnectionRefusedError, FileNotFoundError, OSError):
                self.socket_path.unlink(missing_ok=True)
            else:
                writer.close()
                await writer.wait_closed()
                raise RuntimeError(f"Discord hub is already listening on {self.socket_path}")
        self._server = await asyncio.start_unix_server(
            self._serve_client, path=str(self.socket_path), limit=2 * 1024 * 1024,
        )
        self.socket_path.chmod(0o600)
        logger.info("Discord hub listening on %s (pid %s)", self.socket_path, os.getpid())

    async def stop(self) -> None:
        self._stopping = True
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
        for client in list(self._clients.values()):
            client.writer.close()
        for adapter in list(self._adapters.values()):
            await adapter.disconnect()
        self._adapters.clear()
        self._adapter_tokens.clear()
        await self.matrix.stop()
        await self.browser_sidebar.stop()
        self.socket_path.unlink(missing_ok=True)

    async def _disconnect_adapter_with_deadline(self, adapter: Any, context: str) -> None:
        """Stop the event producer before detachable adapter cleanup."""
        # Recovery cannot let a slow disconnect strand a reconnecting bot after the deadline.
        adapter._disconnecting = True
        bot_task = getattr(adapter, "_bot_task", None)
        if bot_task is not None and not bot_task.done():
            bot_task.cancel()
        task = asyncio.ensure_future(adapter.disconnect())
        try:
            done, _pending = await asyncio.wait(
                {task}, timeout=_ADAPTER_DISCONNECT_TIMEOUT_SECONDS)
            if task in done:
                await task
            else:
                logger.warning(
                    "Discord hub %s cleanup timed out after %.1fs; continuing",
                    context, _ADAPTER_DISCONNECT_TIMEOUT_SECONDS,
                )
        finally:
            if not task.done():
                task.cancel()
                task.add_done_callback(consume_detached_task_result)
            # Scoped-lock ownership is PID-based, and all hub adapters share one PID.
            # Release and disarm the old instance before a replacement can acquire the
            # token, so detached cleanup cannot unlink that replacement's lock later.
            adapter._release_platform_lock()

    @staticmethod
    def _pin_gate_state(adapter: Any, gate_credential: Optional[str],
                        gate_env: Optional[Dict[str, Any]]) -> None:
        # The attaching gateway resolved the judge credential and gate env under ITS
        # profile's scope; pin them hub-side so gate reads never fall back to this
        # hub process's (unscoped, possibly default-profile) env. "" pins "no key" —
        # fail closed. Only known gate keys with string values cross; missing keys
        # stay unset so gate readers fall through to config.extra. A legacy attach
        # without gate_env leaves any existing pin untouched.
        adapter._hub_gate_credential = str(gate_credential or "")
        if gate_env is not None:
            from plugins.platforms.discord.adapter import _GATE_ENV_KEYS
            adapter._hub_gate_env = {
                key: gate_env[key] for key in _GATE_ENV_KEYS
                if isinstance(gate_env.get(key), str)
            }

    async def _attach_adapter(self, generation_id: str, config_data: Dict[str, Any], profile: str,
                              profile_routes: Optional[list] = None,
                              gate_credential: Optional[str] = None,
                              reaction_gate_reload: Optional[Dict[str, Any]] = None,
                              hermes_home: Optional[str] = None,
                              gate_env: Optional[Dict[str, Any]] = None) -> None:
        from gateway.config import PlatformConfig
        from gateway.platforms.helpers import ThreadParticipationTracker
        from gateway.profile_routing import parse_profile_routes
        from plugins.platforms.discord import outbox_free, outbox_notice
        from plugins.platforms.discord.adapter import DiscordAdapter

        if hermes_home is not None:
            hermes_home = str(hermes_home).strip()
            if not hermes_home:
                raise ValueError("Discord hub attach hermes_home must be non-empty when supplied")

        config = PlatformConfig.from_dict(config_data)
        if not config.token:
            raise RuntimeError("Discord hub attach has no bot token")
        key = _token_key(config.token)
        profile_name = profile or "default"
        # One token has one lifecycle: a concurrent attach waits for either the
        # live adapter or the failed attempt's bounded cleanup.
        async with self._adapter_locks.setdefault(key, asyncio.Lock()):
            if self._stopping:
                raise RuntimeError("Discord hub is stopping")
            self._adapter_profiles.setdefault(key, set()).add(profile_name)
            routes = parse_profile_routes(profile_routes)
            previous_routes = self._adapter_routes.get(key)
            if routes:
                merged = {(route.name, route.profile, route.bot_profile): route
                          for route in [*self._adapter_routes.get(key, []), *routes]}
                self._adapter_routes[key] = sorted(
                    merged.values(), key=lambda route: route.specificity, reverse=True)
            if key in self._adapters:
                adapter = self._adapters[key]
                current_scope = getattr(adapter, "_hub_reaction_gate_reload_scope", None)
                if isinstance(current_scope, dict):
                    current_profile = str(current_scope.get("profile_name") or "default")
                else:
                    # Compatibility with an adapter connected before hub scope capture:
                    # its watcher already captured the owning profile's identity.
                    current_profile = str(getattr(adapter, "_reaction_gate_profile_name", "") or "")
                current_profile = current_profile.strip() or "default"
                incoming_profile = profile_name.strip() or "default"
                may_adopt = current_profile == incoming_profile or (
                    current_profile == "default" and incoming_profile != "default"
                )
                if may_adopt:
                    if current_profile != incoming_profile:
                        # A new owner starts clean: no evidence from the previous profile's
                        # gate, and no live reload from that profile's file. Naming its own
                        # file below turns live reload back on.
                        adapter._response_gate = None
                        adapter._response_gate_reloadable = False
                    # A same-profile gateway restart re-attaches with its CURRENT
                    # config: refresh everything derived from it so config.yaml
                    # changes apply without a hub restart. The websocket and the
                    # adapter identity stay; the token key IS the identity, so the
                    # incoming config cannot pin a different token onto the live
                    # client. Method guards keep pre-refresh adapters attachable.
                    adapter.config = config
                    self._pin_gate_state(adapter, gate_credential, gate_env)
                    for method in ("_snapshot_gate_env", "_capture_response_gate_credential",
                                   "_response_gate_init"):
                        if callable(getattr(adapter, method, None)):
                            getattr(adapter, method)()
                    if callable(getattr(adapter, "_get_allowed_users", None)):
                        adapter._allowed_user_ids = adapter._get_allowed_users()
                    if callable(getattr(adapter, "_get_allowed_roles", None)):
                        adapter._allowed_role_ids = adapter._get_allowed_roles()
                if reaction_gate_reload is not None and may_adopt:
                    next_scope = dict(reaction_gate_reload)
                    next_scope["profile_name"] = incoming_profile
                    if not str(next_scope.get("config_path") or "").strip():
                        raise ValueError("Discord hub reaction-gate reload scope requires config_path")
                    # Keep the shared Discord transport, but atomically replace the
                    # watcher owner (its judge credential was re-pinned above). The
                    # new watcher's boot reconciliation applies the profile's file.
                    adapter._hub_reaction_gate_reload_scope = next_scope
                    adapter._reaction_gate_start_reload_watcher()
                # The tracker owner is pinned independently of the reaction-gate
                # scope so the adoption rule also holds for home-only attaches;
                # legacy adapters fall back to the gate identity computed above.
                thread_owner = str(
                    getattr(adapter, "_hub_thread_scope_profile", "") or ""
                ).strip() or current_profile
                adapter._profile_home = outbox_free.pinned_home(
                    getattr(adapter, "_profile_home", None) or "", thread_owner, incoming_profile, hermes_home or "")
                # An already connected client reports ready only once, possibly before this home was known.
                ready = getattr(adapter, "_ready_event", None)
                if ready is not None and ready.is_set():
                    outbox_notice.start(adapter)
                if hermes_home is not None:
                    may_adopt_home = thread_owner == incoming_profile or (
                        thread_owner == "default" and incoming_profile != "default"
                    )
                    if may_adopt_home:
                        # Rebind to the adopting profile's home. The new tracker
                        # reloads from that home's file, so the previous owner's
                        # in-memory set is not carried across.
                        adapter._threads = ThreadParticipationTracker("discord", home=hermes_home)
                        adapter._hub_thread_scope_profile = incoming_profile
                return
            adapter = DiscordAdapter(config)
            adapter._owner_profile = None
            self._pin_gate_state(adapter, gate_credential, gate_env)
            if reaction_gate_reload is not None:
                # The owning gateway captured these under its profile scope. Once
                # supplied, never substitute the hub process's default-profile home.
                adapter._hub_reaction_gate_reload_scope = dict(reaction_gate_reload)
                adapter._hub_reaction_gate_reload_scope["profile_name"] = profile_name
            # Never None here: connect() would then capture the hub process's own home.
            adapter._profile_home = hermes_home or ""
            if hermes_home is not None:
                # Pin the thread tracker to the attaching profile's home before
                # connect(); legacy attaches keep the hub-local default.
                adapter._threads = ThreadParticipationTracker("discord", home=hermes_home)
                adapter._hub_thread_scope_profile = profile_name.strip() or "default"
            adapter.gateway_runner = _HubProfileResolver(self, key)
            adapter.handle_message = self._make_inbound_handler(adapter, key)
            adapter._fatal_error_handler = (
                lambda failed: self._handle_adapter_fatal_error(key, failed))
            try:
                connected = await adapter.connect()
                if not connected:
                    raise RuntimeError(
                        getattr(adapter, "_fatal_error_message", None) or "Discord connection failed")
                if self._stopping:
                    raise RuntimeError("Discord hub is stopping")
                self._adapters[key] = adapter
                self._adapter_tokens[key] = config.token
            except BaseException:
                profiles = self._adapter_profiles.get(key)
                if profiles is not None:
                    profiles.discard(profile_name)
                    if not profiles:
                        self._adapter_profiles.pop(key, None)
                if previous_routes is None:
                    self._adapter_routes.pop(key, None)
                else:
                    self._adapter_routes[key] = previous_routes
                try:
                    await self._disconnect_adapter_with_deadline(adapter, "failed-attach")
                except Exception:
                    logger.exception("Discord hub failed-attach cleanup failed")
                raise

    async def _handle_adapter_fatal_error(self, token_key: str, adapter: Any) -> None:
        """Evict a failed adapter and make its gateways use their normal reconnect path."""
        if not adapter.fatal_error_retryable:
            return
        async with self._adapter_locks.setdefault(token_key, asyncio.Lock()):
            # A delayed callback belongs to the old transport, not its replacement;
            # intentional hub shutdown owns teardown and must not trigger reattachment.
            if self._stopping or self._adapters.get(token_key) is not adapter:
                return
            self._adapters.pop(token_key, None)
            self._adapter_tokens.pop(token_key, None)
            for client in list(self._clients.values()):
                if client.token_key == token_key:
                    # EOF becomes retryable discord_hub_disconnected in hub_client;
                    # its gateway queues reconnect while this token lock holds teardown.
                    client.writer.close()
            try:
                await self._disconnect_adapter_with_deadline(adapter, "fatal-adapter")
            except Exception:
                # The failed instance is already evicted, so a later attach can retry.
                logger.exception("Discord hub fatal-adapter cleanup failed")

    def _make_inbound_handler(self, adapter: Any, token_key: str):
        async def _deliver(event: Any) -> None:
            from gateway.run_drain_queue import serialize_drain_event

            # Same admission receipt as the base handle_message: True only when
            # a live gateway generation took the record (scheduled/queued).
            event._gateway_accepted = False
            key = adapter._event_session_key(event)
            raw = getattr(event, "raw_message", None)
            message_id = str(getattr(event, "message_id", "") or "")
            if raw is not None and message_id:
                raw_key = f"{token_key}:{message_id}"
                self._raw_messages.pop(raw_key, None)
                self._raw_messages[raw_key] = raw
                while len(self._raw_messages) > 4096:
                    self._raw_messages.popitem(last=False)
            record = serialize_drain_event(key, event)
            record["discord_token"] = token_key
            generation = await self._router_for(token_key).route(key, record)
            event._gateway_accepted = generation is not None
        return _deliver

    async def _serve_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        client: Optional[_Client] = None
        try:
            while not self._stopping:
                line = await reader.readline()
                if not line:
                    break
                request = json.loads(line)
                if request.get("type") == "control_result" and client is not None:
                    future = client.controls.pop(str(request.get("id") or ""), None)
                    if future is not None and not future.done():
                        if request.get("error"):
                            future.set_exception(RuntimeError(request["error"]))
                        else:
                            future.set_result(request.get("result"))
                    continue
                request_id = request.get("id")
                try:
                    method = request.get("method")
                    params = request.get("params") or {}
                    if method == "attach":
                        generation = str(params.get("generation_id") or "").strip()
                        if not generation:
                            raise ValueError("generation_id is required")
                        if generation in self._clients:
                            raise ValueError("generation_id is already attached")
                        client = _Client(generation, reader, writer, asyncio.Lock(), {})
                        config_data = params.get("config") or {}
                        platform_name = str(params.get("platform") or "discord")
                        peer_pid = _socket_peer_pid(writer)
                        gateway_pid = int(params.get("gateway_pid") or 0)
                        client.gateway_pid = gateway_pid
                        client.peer_pid = peer_pid
                        if peer_pid is not None and gateway_pid and gateway_pid != peer_pid:
                            raise RuntimeError("attached gateway PID does not match the socket peer")
                        attach_result: Dict[str, Any] = {}
                        if platform_name == "matrix":
                            token_key, router = await self.matrix.attach(
                                config_data=config_data,
                                profile=str(params.get("profile") or "default"),
                                profile_routes=params.get("profile_routes") or [],
                                hermes_home=str(params.get("hermes_home") or ""),
                                secret_scope=params.get("secret_scope") or {},
                            )
                            client.platform = "matrix"
                        elif platform_name == "browser_sidebar":
                            client.platform = "browser_sidebar"
                            token_key = ""
                            attach_result, router = await self.browser_sidebar.attach(
                                client, config_data, str(params.get("profile") or "default"),
                                store_dir=self.socket_path.parent,
                                session_key=str(params.get("session_key") or ""),
                            )
                        elif platform_name == "discord":
                            token_key = _token_key(str(config_data.get("token") or ""))
                            await self._attach_adapter(
                                generation, config_data, str(params.get("profile") or "default"),
                                params.get("profile_routes") or [],
                                params.get("gate_credential"),
                                reaction_gate_reload=params.get("reaction_gate_reload"),
                                hermes_home=params.get("hermes_home"),
                                gate_env=params.get("gate_env"))
                            router = self._router_for(token_key)
                        else:
                            raise ValueError(f"unknown hub platform: {platform_name}")
                        if params.get("overlap_predecessor_pid"):
                            client.overlap_claim = {
                                "pid": gateway_pid,
                                "start_time": int(params.get("gateway_start_time") or 0),
                                "gateway_home": str(params.get("gateway_home") or ""),
                                "generation_id": generation,
                                "peer_pid": peer_pid,
                                "predecessor_pid": int(params["overlap_predecessor_pid"]),
                            }
                            if not self._successors.attach(**client.overlap_claim):
                                logger.warning(
                                    "Gateway PID %d attached as the successor of PID %d without a spawn "
                                    "record in this hub; it is served as an ordinary client",
                                    gateway_pid, client.overlap_claim["predecessor_pid"],
                                )
                        client.token_key = token_key
                        client.router = router
                        self._clients[generation] = client
                        if client.router is not None:
                            client.router.attach(
                                generation, client.deliver, gateway_pid=gateway_pid,
                            )
                        await client.send({"id": request_id, "result": {
                            "generation_id": generation, "pid": os.getpid(),
                            "token_key": token_key, **attach_result,
                        }})
                        if client.router is not None:
                            await client.router.replay_undelivered()
                        continue
                    if client is None and method not in {"sync_rpc", "overlap_successors", "browser_sidebar_status", "hub_build"}:
                        raise RuntimeError("attach is required before hub RPC")
                    if client is not None and method in _CONCURRENT_RPC_METHODS:
                        # Platform API calls (Discord REST, Matrix) can sit in a
                        # rate-limit sleep for minutes. Run them off the read
                        # loop so this generation's register/route/handoff and
                        # control_result lines keep flowing meanwhile.
                        self._spawn_client_rpc(client, request_id, str(method), params)
                        continue
                    result = await self._dispatch(client, str(request.get("method") or ""), params)
                    if client is None:
                        await self._write_response(writer, {"id": request_id, "result": result})
                    else:
                        await client.send({"id": request_id, "result": result})
                except Exception as exc:
                    logger.exception("Discord hub RPC failed")
                    await self._write_response(writer, {"id": request_id, "error": str(exc)})
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        except Exception:
            logger.exception("Discord hub client connection failed")
        finally:
            if client is not None:
                if client.platform == "matrix":
                    self.matrix.detach(client)
                elif client.platform == "browser_sidebar":
                    self.browser_sidebar.detach(client)
                else:
                    await self._reap_client_processing_reactions(client)
                self._clients.pop(client.generation_id, None)
                if client.router is not None:
                    client.router.detach(client.generation_id)
                for future in client.controls.values():
                    if not future.done():
                        future.cancel()
                client.controls.clear()
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    def _spawn_client_rpc(self, client: _Client, request_id: Any, method: str,
                          params: Dict[str, Any]) -> None:
        async def _run() -> None:
            try:
                result = await self._dispatch(client, method, params)
                payload: Dict[str, Any] = {"id": request_id, "result": result}
            except Exception as exc:
                logger.exception("Discord hub RPC failed")
                payload = {"id": request_id, "error": str(exc)}
            with contextlib.suppress(Exception):
                await client.send(payload)

        task = asyncio.create_task(_run())
        self._rpc_tasks.add(task)
        task.add_done_callback(self._rpc_tasks.discard)

    @staticmethod
    async def _write_response(writer: asyncio.StreamWriter, payload: Dict[str, Any]) -> None:
        writer.write((json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8"))
        await writer.drain()

    async def _dispatch(self, client: _Client, method: str, params: Dict[str, Any]) -> Any:
        if method == "hub_build":
            return {"sha": self.build_sha, "pid": os.getpid()}
        if method == "overlap_successors":
            return {"successors": self._successors.snapshot()}
        if method == "browser_sidebar_status":
            return self.browser_sidebar.status()
        if method == "browser_send":
            if client is None or client.platform != "browser_sidebar":
                raise ValueError("an attached browser sidebar generation is required")
            return await self.browser_sidebar.send(client, params.get("frame"))
        if method == "register_matrix_prompt":
            if client is None or client.platform != "matrix":
                raise ValueError("an attached Matrix generation is required")
            return self.matrix.register_prompt(client, str(params.get("event_id") or ""))
        if method == "unregister":
            version = params.get("version")
            return (client.router or self.router).unregister(
                str(params["session_key"]), client.generation_id,
                int(version) if version is not None else None)
        if method == "register":
            return await (client.router or self.router).register(
                str(params["session_key"]), client.generation_id, params.get("event_id"),
            )
        if method == "route":
            return await (client.router or self.router).route(
                str(params["session_key"]), params["record"],
            )
        if method == "handoff":
            target_pid = params.get("target_pid")
            event_version = params.get("event_version")
            return await (client.router or self.router).handoff(
                str(params["session_key"]), client.generation_id,
                int(params["version"]), params["record"],
                target_pid=int(target_pid) if target_pid is not None else None,
                event_version=int(event_version) if event_version is not None else None,
            )
        if method == "delivery_receipt":
            # Deliberately NOT in _CONCURRENT_RPC_METHODS: the receipt must be
            # applied in wire order, after this client's earlier handoff RPCs.
            return await (client.router or self.router).confirm_delivery(
                str(params["session_key"]), client.generation_id,
                int(params["version"]),
            )
        if method == "ping":
            return {
                "pid": os.getpid(),
                "current_generation": (client.router or self.router).current_generation,
            }
        if method == "generation_control":
            if client is None:
                raise RuntimeError("an attached generation is required")
            target = (client.router or self.router).current_generation
            if not target or target == client.generation_id:
                raise RuntimeError("no newer generation is attached to receive a control")
            return await self._request_generation_control(
                target, str(params.get("method") or ""), dict(params.get("params") or {}),
                timeout=float(params.get("timeout") or 30),
            )
        if method == "spawn_gateway":
            return await self._spawn_gateway(params)
        if method == "register_spawned_gateway":
            if client is None:
                raise RuntimeError("an attached predecessor is required")
            predecessor_pid = int(params.get("predecessor_pid") or 0)
            if predecessor_pid != client.gateway_pid:
                raise RuntimeError("attached gateway is not the claimed predecessor")
            if client.peer_pid != predecessor_pid:
                raise RuntimeError("socket peer is not the claimed predecessor")
            pid = int(params.get("pid") or 0)
            home = str(params.get("hermes_home") or "")
            if not home:
                raise ValueError("hermes_home is required")
            self._record_successor(pid, home, predecessor_pid)
            return {"pid": pid}
        if method == "rpc":
            if client is not None and client.platform == "matrix":
                return await self.matrix.rpc(client, params)
            return await self._adapter_rpc(client, params)
        if method == "sync_rpc":
            requested = str(params.get("method") or "")
            if params.get("platform") == "matrix":
                if requested not in _MATRIX_SYNC_RPC_METHODS:
                    raise ValueError(f"Matrix adapter method is not synchronous: {requested}")
                return await self.matrix.rpc(client, params)
            if requested not in _SYNC_RPC_METHODS:
                raise ValueError(f"Discord adapter method is not synchronous: {requested}")
            return await self._adapter_rpc(client, params)
        raise ValueError(f"unknown hub method: {method}")

    async def _reap_client_processing_reactions(self, client: _Client) -> None:
        """Remove processing 👀 reactions owned by a detaching gateway generation."""
        if not client.processing_reactions:
            return
        adapter = self._adapters.get(client.token_key)
        live_client = getattr(adapter, "_client", None) if adapter else None
        hub_user = getattr(live_client, "user", None)
        raw_keys = list(client.processing_reactions)
        client.processing_reactions.clear()
        for raw_key in raw_keys:
            message = self._raw_messages.get(raw_key)
            if message is None or hub_user is None:
                continue
            with contextlib.suppress(Exception):
                # Same live-session rule as the reaction RPC branch of
                # _adapter_rpc: the cached message binds the session of the
                # client that RECEIVED it, which a reconnect has since closed,
                # so message.remove_reaction would die with
                # RuntimeError('Session is closed') inside this suppress and
                # the 👀 would stay. Issue the removal on the adapter's
                # CURRENT session with the library's own route. When the
                # adapter (and with it hub_user) is gone there is no live
                # session to use — skip, the same best-effort outcome the
                # cached-message path produced in that case.
                state = live_client._connection
                route, args = _reaction_http_route(
                    state.self_id, "remove_reaction", _PROCESSING_REACTION_EMOJI,
                    message.channel.id, message.id, member_id=hub_user.id)
                await getattr(state.http, route)(*args)

    async def _adapter_rpc(self, client: _Client, params: Dict[str, Any]) -> Any:
        token_key = str(params.get("token_key") or "")
        adapter = self._adapters.get(token_key)
        if adapter is None:
            raise RuntimeError("Discord hub connection is unavailable")
        method = str(params.get("method") or "")
        if method in {"add_reaction", "remove_reaction"}:
            message_id = str(params.get("message_id") or "")
            raw_key = f"{token_key}:{message_id}"
            message = self._raw_messages.get(raw_key)
            if message is None:
                return False
            emoji = params.get("emoji")
            # The cached message binds the session of the client that received
            # it (message._state.http); after the hub reconnects a fresh client
            # that session is closed and the call dies with
            # RuntimeError('Session is closed'). Issue the HTTP call on the
            # adapter's CURRENT client session instead, with the same route and
            # arguments discord.Message.add_reaction/remove_reaction would use.
            state = adapter._client._connection
            if method == "remove_reaction":
                member = adapter._client.user
                route, args = _reaction_http_route(
                    state.self_id, method, emoji, message.channel.id, message.id,
                    member_id=member.id)
                result = await getattr(state.http, route)(*args)
                if emoji == _PROCESSING_REACTION_EMOJI and result is not False:
                    client.processing_reactions.pop(raw_key, None)
            else:
                route, args = _reaction_http_route(
                    state.self_id, method, emoji, message.channel.id, message.id)
                result = await getattr(state.http, route)(*args)
                if emoji == _PROCESSING_REACTION_EMOJI and result is not False:
                    client.processing_reactions.pop(raw_key, None)
                    client.processing_reactions[raw_key] = None
                    while len(client.processing_reactions) > _MAX_TRACKED_PROCESSING_REACTIONS:
                        client.processing_reactions.popitem(last=False)
            return True if result is None else result
        if method.startswith("_") or method in {"connect", "disconnect"}:
            raise ValueError("Discord RPC method is not public")
        fn = getattr(adapter, method, None)
        if not callable(fn):
            raise ValueError(f"Discord adapter has no RPC method {method}")
        args = list(params.get("args") or [])
        kwargs = dict(params.get("kwargs") or {})
        if method == "format_tool_preview" and args and isinstance(args[0], dict):
            from agent.display import ToolPreview
            args[0] = ToolPreview(**args[0])
        elif method == "claim_startup_resume_inbound" and len(args) > 1 and isinstance(args[1], dict):
            from gateway.session import SessionSource
            args[1] = SessionSource.from_dict(args[1])
        elif method == "on_processing_complete" and len(args) == 2 and isinstance(args[0], dict):
            from gateway.platforms.event import ProcessingOutcome
            from gateway.run_drain_queue import deserialize_drain_event

            record = args[0]
            _session_key, event = deserialize_drain_event(record)
            event._gateway_replay_message_ids = [
                str(message_id) for message_id in record.get("_gateway_replay_message_ids", ())
                if str(message_id)
            ]
            event._drain_snapshot_owned = bool(record.get("_drain_snapshot_owned"))
            event._gateway_processing_deferred = bool(record.get("_gateway_processing_deferred"))
            raw_message = self._raw_messages.get(f"{token_key}:{event.message_id}")
            if raw_message is not None:
                event.raw_message = raw_message
            args[0] = event
            args[1] = ProcessingOutcome(args[1])
        callback_keyword = _PICKER_CALLBACK_KWARGS.get(method)
        if callback_keyword is not None:
            if client is None:
                raise ValueError("Discord pickers require an attached gateway")
            marker = kwargs.get(callback_keyword) or {}
            picker_id = str(marker.get("picker_id") or "")
            if not picker_id:
                raise ValueError("Discord picker callback id is required")

            async def invoke_picker(*callback_args: Any) -> Any:
                return await self._request_generation_control(
                    client.generation_id, "invoke_picker_callback",
                    {"picker_id": picker_id, "args": list(callback_args)}, timeout=120)

            kwargs[callback_keyword] = invoke_picker
        result = fn(*args, **kwargs)
        if inspect.isawaitable(result):
            result = await result
        return _send_result_dict(result)

    async def _request_generation_control(self, generation_id: str, method: str,
                                          params: Dict[str, Any], *, timeout: float = 15) -> Any:
        client = self._clients.get(generation_id)
        if client is None:
            raise RuntimeError("Discord picker owner detached")
        return await self._request_client_control(client, method, params, timeout=timeout)

    async def _request_client_control(self, client: _Client, method: str,
                                      params: Dict[str, Any], *, timeout: float = 15) -> Any:
        control_id = uuid.uuid4().hex
        future = asyncio.get_running_loop().create_future()
        client.controls[control_id] = future
        try:
            await client.send({"type": "control", "id": control_id, "method": method, "params": params})
            return await asyncio.wait_for(future, timeout=timeout)
        finally:
            client.controls.pop(control_id, None)

    def _record_successor(self, pid: int, home: str, predecessor_pid: int) -> None:
        """Record a spawned successor, and attest it now if it attached before its record existed."""
        self._successors.record_spawn(pid, home, predecessor_pid)
        for client in self._clients.values():
            if client.overlap_claim is not None and client.gateway_pid == pid:
                try:
                    self._successors.attach(**client.overlap_claim)
                except RuntimeError as exc:
                    logger.warning("Attached gateway PID %d is not the recorded successor: %s", pid, exc)

    async def _spawn_gateway(self, params: Dict[str, Any]) -> Dict[str, Any]:
        from gateway.overlap_registry import _parse_ancestors
        from plugins.platforms.discord.overlap_spawn import spawn_gateway_successor

        home = str(params.get("hermes_home") or "")
        if not home:
            raise ValueError("hermes_home is required")
        try:
            predecessor_pid = int(params.get("predecessor_pid") or 0)
        except (TypeError, ValueError) as exc:
            raise ValueError("predecessor_pid must be a positive integer") from exc
        if predecessor_pid <= 0:
            raise ValueError("predecessor_pid must be a positive integer")

        process = await asyncio.to_thread(
            spawn_gateway_successor, home=home, predecessor_pid=predecessor_pid,
            ancestors=_parse_ancestors(params.get("ancestors")),
        )
        self._record_successor(process.pid, home, predecessor_pid)
        return {"pid": process.pid}

    async def serve_forever(self) -> None:
        if self._server is None:
            await self.start()
        assert self._server is not None
        async with self._server:
            await self._server.serve_forever()


class _HubProfileResolver:
    """Minimal profile-route seam used by BasePlatformAdapter.build_source()."""

    def __init__(self, server: DiscordHubServer, token_key: str) -> None:
        self.server = server
        self.token_key = token_key

    def _profile_name_for_source(self, source: Any, adapter_profile: Optional[str] = None) -> Optional[str]:
        profiles = self.server._adapter_profiles.get(self.token_key) or {"default"}
        # A dedicated bot has one unambiguous runtime profile. Shared bots use
        # the same conjunctive profile routes as an in-process gateway.
        if len(profiles) == 1:
            return next(iter(profiles))
        from gateway.profile_routing import ProfileRouteRejected, match_profile_route
        transport_profile = None if "default" in profiles else adapter_profile
        route = match_profile_route(
            self.server._adapter_routes.get(self.token_key, []), "discord",
            guild_id=getattr(source, "guild_id", None), chat_id=getattr(source, "chat_id", None),
            thread_id=getattr(source, "thread_id", None), parent_chat_id=getattr(source, "parent_chat_id", None),
            adapter_profile=transport_profile, user_id=getattr(source, "user_id", None),
        )
        if route is not None:
            if route.profile not in profiles:
                raise ProfileRouteRejected(route.profile)
            return route.profile
        return "default" if "default" in profiles else sorted(profiles)[0]


def main() -> None:
    import argparse
    from hermes_cli.build_info import get_code_identity
    from hermes_logging import setup_logging

    # Read before anything slow: an update may move the checkout under this process.
    build_sha = get_code_identity()["sha"]
    parser = argparse.ArgumentParser(description="Own shared platform transports for attached Hermes gateways")
    parser.add_argument("--socket", type=Path, default=default_socket_path())
    args = parser.parse_args()
    setup_logging()
    hub = DiscordHubServer(args.socket, build_sha=build_sha)

    async def _run() -> None:
        await hub.start()
        try:
            await hub.serve_forever()
        finally:
            await hub.stop()

    try:
        asyncio.run(_run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
