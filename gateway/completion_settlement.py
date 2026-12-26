"""Settles a background result by the turn that receives it, not by its acceptance.

An adapter accepts a result by scheduling a task or queueing the event. Until an agent run gets
its text, the ledger row stays claimed and its hold keeps a restart waiting.
``internal/restartplan`` states the rule (``SettleAcceptedResult``).
"""

import contextvars
import time

from gateway.platforms.event import ProcessingOutcome

# Well inside the 300s after which another consumer may take over a claim.
_CLAIM_RENEW_SECONDS = 60.0


def settlement_operation(outcome: ProcessingOutcome) -> str:
    """The agent run that gets the result, or the successor's confirmation, delivers it. Any other
    end hands the row back for the next start to replay."""
    return "complete" if outcome is ProcessingOutcome.SUCCESS else "return"


class CompletionSettlement:
    """The ledger claims and dedup identities behind one result turn. Travels with the event as
    its replay completion callback; the first settlement wins."""
    needs_turn = True

    def __init__(self, runner):
        self.claims, self._identities, self._holds = [], [], []
        self._runner = runner
        # The turn settles outside the profile scope that resolves these claims' ledger.
        self._scope = contextvars.copy_context()
        self._renewed_at = time.time()
        self._open = runner.__dict__.setdefault("_unsettled_completions", {})
        self._open[id(self)] = self

    def add(self, evt: dict, claim_id: str) -> None:
        if claim_id:
            self.claims.append((evt["delegation_id"], claim_id))

    def own_identity(self, evt: dict) -> bool:
        """False when another delivery of the same completion is under way or done."""
        identity = self._runner._completion_delivery_identity(evt)
        if identity is None:
            return True
        if self._runner._completion_identity_seen(identity, claim=True):
            return False
        self._identities.append(identity)
        return True

    def hold_restart(self) -> None:
        """A result restored from an earlier process has no hold of its own yet."""
        from tools.async_delegation_restart import hold_accepted_completion
        self._holds = [delegation_id for delegation_id, _claim_id in self.claims
                       if hold_accepted_completion(delegation_id)]

    def __call__(self, outcome: ProcessingOutcome) -> bool:
        return self.close(settlement_operation(outcome))

    def close(self, operation: str) -> bool:
        """False when it was settled before, for example by stop() while the agent was built."""
        if self._open.pop(id(self), None) is None:
            return False
        self._apply(operation)
        from tools.async_delegation_restart import _release_completion_hold
        for delegation_id in self._holds:
            _release_completion_hold(delegation_id)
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
