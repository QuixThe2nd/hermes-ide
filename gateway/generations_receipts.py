"""Delivery-receipt ledger (Python twin of internal/generations/receipts.go) and the ledger of
repeated offers (twin of offers.go).

The Go module is the canonical statement of the receipt ledger the
transport hub keeps per session; this twin is what the hub runtime
executes (deployments carry no Go toolchain, the same arrangement as
``gateway/generations.py``). Both twins replay the shared scenario tables
``internal/generations/testdata/receipt-cases.json`` and ``offer-cases.json`` — Go in
``receipts_test.go`` and ``offers_test.go``, Python in
``tests/gateway/test_generations_receipts.py``.

Semantics (identical on both sides):

- ``record`` notes one stamped delivery attempt. The hub stamps attempts
  BEFORE the socket write, because a failed write or a cancelled drain is
  ambiguous — the frame may already have reached the generation. The
  entry is what a later delivery receipt or handback resolves against.
- ``confirm`` validates a client's receipt: it succeeds at most once per
  entry and only for the generation the stamp was issued to. An unknown
  version, a foreign recipient, or a replayed receipt is refused without
  state change — an unknown delivery id is never proof of ownership.
- ``consume`` retires a stamp whose event came back through a handoff;
  consumption is itself proof of receipt, so a later receipt of the same
  stamp is unknown and refused.
- ``matches`` / ``find_identity`` answer handoff provenance.

Memory is bounded per session (FIFO eviction of the oldest stamp).
Eviction fails closed on the dedup side only: a receipt for an evicted
version is refused, so the hub falls back to retain-and-replay — it never
drops a copy it cannot prove was received.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from typing import Container, Dict, List, Optional, Tuple

Identity = Tuple[str, str]


@dataclass
class ReceiptEntry:
    """One stamped delivery attempt."""

    version: int
    recipient: str
    kind: str
    value: str
    confirmed: bool = False

    @property
    def identity(self) -> Identity:
        return (self.kind, self.value)


class DeliveryLedger:
    """Bounded per-session ledger of stamped hub deliveries."""

    def __init__(self, max_per_session: int = 1024) -> None:
        if max_per_session <= 0:
            raise ValueError("receipt ledger capacity must be positive")
        self._max = max_per_session
        self._sessions: Dict[str, "OrderedDict[int, ReceiptEntry]"] = {}

    def record(self, session: str, version: int, recipient: str,
               identity: Identity) -> None:
        """Note one stamped delivery attempt.

        Re-recording the same (session, version) with the same payload is
        an idempotent retry: the original entry keeps its position and its
        confirmation. A same-version record with a different recipient or
        identity is a conflict — the hub's counter is strictly increasing,
        so this can only mean a caller bug — and raises without touching
        the ledger.
        """
        entries = self._sessions.setdefault(session, OrderedDict())
        existing = entries.get(version)
        if existing is not None:
            if existing.recipient == recipient and existing.identity == identity:
                return
            raise ValueError(
                f"session {session} version {version} re-stamped with a different delivery")
        entries[version] = ReceiptEntry(version, recipient, identity[0], identity[1])
        while len(entries) > self._max:
            entries.popitem(last=False)

    def confirm(self, session: str, version: int,
                recipient: str) -> Tuple[Optional[ReceiptEntry], bool]:
        """Validate a delivery receipt from ``recipient``.

        The returned entry is non-None only when this call is the first
        valid receipt for the stamp — exactly the case where the caller
        must drop the copy it retained of the ambiguous write.
        """
        entry = self._sessions.get(session, {}).get(version)
        if entry is None or entry.recipient != recipient or entry.confirmed:
            return None, False
        entry.confirmed = True
        return entry, True

    def get(self, session: str, version: int) -> Optional[ReceiptEntry]:
        """The live entry for a stamp, or None (unknown or consumed)."""
        return self._sessions.get(session, {}).get(version)

    def consume(self, session: str, version: int) -> Optional[ReceiptEntry]:
        """Retire the stamp of an event that came back through a handoff."""
        entries = self._sessions.get(session)
        if not entries:
            return None
        return entries.pop(version, None)

    def matches(self, session: str, version: int, recipient: str,
                identity: Identity) -> bool:
        """Was ``version`` issued to ``recipient`` carrying this event?"""
        entry = self._sessions.get(session, {}).get(version)
        return (
            entry is not None
            and entry.recipient == recipient
            and entry.identity == identity
        )

    def find_identity(self, session: str, identity: Identity) -> List[Tuple[int, str]]:
        """Live (version, recipient) stamps carrying this event, in stamp order."""
        entries = self._sessions.get(session)
        if not entries:
            return []
        return [
            (entry.version, entry.recipient)
            for entry in entries.values()
            if entry.identity == identity
        ]

    def session_len(self, session: str) -> int:
        """How many live stamps the session holds (bounded by capacity)."""
        return len(self._sessions.get(session, ()))


class OfferLedger:
    """Background completions the hub took over from the client that started their turn, each with
    the generation holding it (``""`` while the hub retains it). Twin of ``offers.go``."""

    def __init__(self, capacity: int = 1024) -> None:
        self._capacity = capacity
        self._holders: "OrderedDict[str, str]" = OrderedDict()

    def take(self, offer: str, holder: str) -> None:
        self._holders[offer] = holder
        while len(self._holders) > self._capacity:
            self._holders.popitem(last=False)

    def holder(self, offer: str, attached: Container[str]) -> Optional[str]:
        """Who holds the copy already taken, or None when a repeated offer has to be routed."""
        holder = self._holders.get(offer)
        return holder if not holder or holder in attached else None
