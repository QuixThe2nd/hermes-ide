"""Settles a background result by the turn that receives it, not by its acceptance.

An adapter accepts a result by scheduling a task or queueing the event. Until an agent run gets its
text, its row stays claimed and a restart waits (``SettleAcceptedResult`` in ``internal/restartplan``).
A result handed back without a turn is taken back by any running gateway that serves its profile.
"""

import asyncio
import contextlib
import contextvars
import logging
import queue
import time
from pathlib import Path

from gateway.platforms.event import ProcessingOutcome, awaits_turn, settle_replay_completion

logger = logging.getLogger(__name__)

# Well inside the 300s after which another consumer may take over a claim.
_CLAIM_RENEW_SECONDS = 60.0


def settlement_operation(outcome: ProcessingOutcome) -> str:
    """Only the agent run that gets the result, or the successor's confirmation, delivers it."""
    return "complete" if outcome is ProcessingOutcome.SUCCESS else "return"


def hand_over_route(results: int, rows: int) -> str:
    """How a draining gateway gives away an event with this many results, of which this many have a
    ledger row to return. Twin of ``ResolveHandOver`` in ``internal/restartplan``."""
    return "ledger" if results > 0 and rows == results else "hub"


def return_to_ledger(event) -> bool:
    """Give the event's results away through their rows: the next running gateway takes them back.
    False when that would lose something, so that the event has to go through the hub."""
    returnable = getattr(getattr(event, "_gateway_replay_completion", None), "returnable", None)
    if not awaits_turn(event) or not callable(returnable) or not returnable(event):
        return False
    settle_replay_completion(event, ProcessingOutcome.DEFERRED)
    event._gateway_accepted = True  # by the ledger: this gateway must not offer it again
    return True


class CompletionSettlement:
    """The ledger claims and dedup identities behind one result turn. Travels with the event as
    its replay completion callback; the first settlement wins."""
    needs_turn = True

    def __init__(self, runner, text: str = ""):
        self.claims, self._identities, self._holds = [], [], []
        self._results, self._text = 0, text
        self._runner, self._renewed_at = runner, time.time()
        # The turn settles outside the profile scope that resolves these claims' ledger.
        self._scope = contextvars.copy_context()
        self._open = runner.__dict__.setdefault("_unsettled_completions", {})
        self._open[id(self)] = self

    def add(self, evt: dict, claim_id: str) -> None:
        self._results += 1
        if claim_id:
            self.claims.append((evt["delegation_id"], claim_id))

    def returnable(self, event) -> bool:
        """Whether the rows bring back all that *event* carries. A queued event may have absorbed a
        user message, which has no row."""
        if event.text != self._text or event.media_urls:
            return False
        from tools.async_delegation import get_durable_delegation
        scope = self._scope.copy()
        try:
            rows = sum(scope.run(get_durable_delegation, unit) is not None for unit, _claim_id in self.claims)
        except Exception:
            logger.warning("Could not read the rows of a finished result; using the hub", exc_info=True)
            return False
        return hand_over_route(self._results, rows) == "ledger"

    def own_identity(self, evt: dict) -> bool:
        """False when another delivery of the same completion is under way or done."""
        identity = self._runner._completion_delivery_identity(evt)
        if identity is not None:
            if self._runner._completion_identity_seen(identity, claim=True):
                return False
            self._identities.append(identity)
        return True

    def hold_restart(self) -> None:
        """A result restored from an earlier process has no hold of its own yet."""
        from tools.async_delegation_restart import hold_accepted_completion
        self._holds = [unit for unit, _claim_id in self.claims if hold_accepted_completion(unit)]

    def __call__(self, outcome: ProcessingOutcome) -> bool:
        return self.close(settlement_operation(outcome))

    def close(self, operation: str) -> bool:
        """False when it was settled before, for example by stop() while the agent was built."""
        if self._open.pop(id(self), None) is None:
            return False
        self._apply(operation)
        from tools.async_delegation_restart import pause_completion_hold
        for delegation_id in self._holds:
            pause_completion_hold(delegation_id)
        with self._runner._completion_delivery_lock:
            if operation == "complete":
                self._runner._mark_completions_delivered_locked(self._identities)
            else:
                self._runner._completion_deliveries_inflight.difference_update(self._identities)
        return True

    def renew(self) -> None:
        if time.time() - self._renewed_at >= _CLAIM_RENEW_SECONDS:
            self._renewed_at = time.time()
            self._apply("renew")

    def _apply(self, operation: str) -> None:
        scope = self._scope.copy()  # the agent's thread settles while the watcher may renew
        for claim in self.claims:
            scope.run(self._runner._settle_durable_claim, operation, *claim)


def unsettled_completions(runner) -> list:
    return list(runner.__dict__.get("_unsettled_completions", {}).values())


def postpone_retry(evt: dict) -> None:
    """Keep a refused result in the queue, but offer it again later after every refusal."""
    from tools.async_delegation_restart import retry_pause
    evt["_refusals"] = evt.get("_refusals", 0) + 1
    evt["_retry_at"] = time.time() + retry_pause(evt["_refusals"])


def _read_left_behind(home, recover: bool) -> list:
    """The results one profile's ledger has to give away. The ledger is never created by asking."""
    from gateway.run import _profile_runtime_scope
    from tools import async_delegation
    found = queue.Queue()
    with _profile_runtime_scope(Path(home), {}) if home else contextlib.nullcontext():
        if async_delegation._db_path().exists():
            if recover:
                async_delegation.recover_abandoned_delegations()
            async_delegation.restore_undelivered_completions(found, left_behind_only=True)
    return list(found.queue)


async def take_back_completions(runner, recovered: set) -> None:
    """Queue the results other gateways handed back or dead processes left, from every ledger this
    gateway serves. ``recovered`` collects the profiles whose lost children were looked for: the
    process registry does that at start, but only for the launch profile."""
    from gateway.config import Platform
    from tools.async_delegation import is_interim_delegation_event
    from tools.process_registry import process_registry
    primary = getattr(runner, "_primary_profile_name", None)
    for profile, home in {**(runner._served_profile_homes or {}), primary: None}.items():
        try:
            found = await asyncio.to_thread(_read_left_behind, home, bool(home) and profile not in recovered)
            if runner._draining:
                return
            recovered.add(profile)
            queued = {evt.get("delegation_id") for evt in list(process_registry.completion_queue.queue)
                      if not is_interim_delegation_event(evt)}
            for evt in found:
                identity = runner._completion_delivery_identity(evt)
                if evt["delegation_id"] in queued or runner._completion_identity_seen(identity):
                    continue
                runner._enrich_async_delegation_routing(evt)
                # A result without a chat waits for its CLI to be resumed.
                if not (evt.get("platform") or evt.get("origin_session_id") and Platform.API_SERVER in runner.adapters):
                    continue
                # Delivery claims the row in the ledger of the profile its source names: only this one will do.
                source = runner._build_process_event_source(evt)
                if (getattr(source, "profile", None) or primary) == profile:
                    process_registry.completion_queue.put(evt)
        except Exception:  # one broken ledger must not stop the other profiles' results
            logger.debug("Could not take back the results of profile %r", profile, exc_info=True)
