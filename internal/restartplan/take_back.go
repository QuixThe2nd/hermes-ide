package restartplan

import "math"

// CompletionClaimMaxSeconds is how long a consumer's claim keeps a pending
// result away from everyone else. A consumer that is still working on it
// renews the claim well inside this window. Twin of the steal window in
// tools/async_delegation.py::claim_completion_delivery.
const CompletionClaimMaxSeconds = 300.0

// retryPauseMaxSeconds is where the distance between two offers of a refused
// result stops growing: slow enough for an adapter that stays offline all
// night, quick enough that a user does not notice once it is back. Twin of
// _RETRY_PAUSE_MAX_SECONDS in tools/async_delegation_restart.py.
const retryPauseMaxSeconds = 30.0

// RetryPause is the time in seconds before a result that was refused this
// often is offered again: 1, 2, 4, ... up to retryPauseMaxSeconds. A result
// that was never refused does not wait. Twin of
// tools/async_delegation_restart.py::retry_pause.
//
// A refusal costs no delivery attempt, so nothing but this pause stands
// between a full session cap and a retry on every tick of the watcher.
func RetryPause(refusals int) float64 {
	if refusals <= 0 {
		return 0
	}
	return math.Min(math.Exp2(float64(refusals-1)), retryPauseMaxSeconds)
}

// PendingResult is what one pending row of the delegation ledger tells
// another process about who may still be working on it.
type PendingResult struct {
	// Returns counts how often a gateway accepted the result and handed it
	// back without a turn. That gateway kept no copy.
	Returns int
	// OwnerAlive says whether the process that stored the result still runs.
	// Until it hands the result back, it has the result queued.
	OwnerAlive bool
	// ClaimAgeSeconds is the age of the consumer's claim, nil without one.
	ClaimAgeSeconds *float64
	// IdleSeconds is the time since the row last changed. It is negative
	// after the clock moved backwards.
	IdleSeconds float64
}

// MayTakeBack decides whether a running gateway may queue a pending result it
// does not have. Twin of tools/async_delegation_restart.py::may_take_back.
//
// The ledger is shared by every gateway, CLI and TUI of a profile, and a row
// that merely waits in a live process's queue looks as pending as one that
// nobody has. Only two things prove that nobody has it: a gateway handed it
// back, or the process that stored it is gone. A fresh claim overrides both,
// because its consumer may be about to deliver. A claim dated in the future
// counts as fresh, since the ledger would not let anyone else claim it.
//
// A row that was handed back waits for its RetryPause, so a gateway that
// refuses the result again and again does not take it back at once.
func MayTakeBack(result PendingResult) bool {
	if age := result.ClaimAgeSeconds; age != nil && *age <= CompletionClaimMaxSeconds {
		return false
	}
	if result.OwnerAlive && result.Returns <= 0 {
		return false
	}
	return !CompletionHoldLive(result.IdleSeconds, RetryPause(result.Returns))
}
