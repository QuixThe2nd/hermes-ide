// Live incident this rule closes: Discord answered every later edit of a turn's
// progress bubble with ``404 Not Found (error code: 10008): Unknown Message``
// after the bubble had been deleted. Each failure logged an ERROR with a
// traceback, the bar stayed frozen at its last state, and every further tool row
// went out as its own message, so one live bar turned into a wall of rows.
//
// The failure is a race, not a fault: nothing is wrong with the request, the
// target simply stopped existing. That is why the adapter reports it as a typed
// not_found at INFO level and the recovery is a repost, not a retry.
//
// Reposting is also why the adopted id matters: the dead id would fail
// identically on every later tick, so a repost that is not adopted is just a
// slower freeze.
//
// The second element is a rule the caller must not skip: a repost of a repost
// does not exist. RepostAttempted is the input that makes "never loop"
// expressible and assertable here instead of only implied by control flow.
//
package editrecovery

// Outcome is what the progress lane does with a failed bubble edit.
type Outcome string

const (
	// OutcomeNone: the edit landed.
	OutcomeNone Outcome = "none"
	// OutcomeRetry: connection-shaped failure; edit the same message again next tick.
	OutcomeRetry Outcome = "retry"
	// OutcomeRepost: the target message is gone; post the text again, adopt the new id.
	OutcomeRepost Outcome = "repost"
	// OutcomeGiveUp: permanent and not recoverable by reposting.
	OutcomeGiveUp Outcome = "give_up"
)

// ErrorKindNotFound is the platform-neutral send-error kind (SEND_ERROR_KINDS in
// gateway/platforms/base.py) for a chat, thread or message the platform does not have.
// Only the message-level form is recoverable by reposting.
const ErrorKindNotFound = "not_found"

// Decision is one failed bubble edit reduced to the facts the rule needs. It mirrors the
// keyword arguments of TurnRunner._edit_failure_outcome one for one.
type Decision struct {
	// Success reports that the edit landed.
	Success bool
	// ErrorKind is the platform-neutral kind of the failure (SEND_ERROR_KINDS).
	ErrorKind string
	// Retryable marks a connection-shaped failure, retry-safe on the same message id.
	Retryable bool
	// ChatLevelNotFound marks a not_found that means the whole chat is gone, not one
	// message inside it.
	ChatLevelNotFound bool
	// RepostAttempted marks that this bubble was already reposted once after a
	// not_found; a second failure ends the recovery so it can never loop.
	RepostAttempted bool
}

// Decide maps one failed bubble edit to the lane's next move.
func Decide(in Decision) Outcome {
	if in.Success {
		return OutcomeNone
	}
	if in.Retryable {
		return OutcomeRetry
	}
	if in.ErrorKind == ErrorKindNotFound {
		if in.ChatLevelNotFound || in.RepostAttempted {
			return OutcomeGiveUp
		}
		return OutcomeRepost
	}
	return OutcomeGiveUp
}

// ValidOutcome reports whether o is one of the four outcomes this contract allows.
func ValidOutcome(o Outcome) bool {
	switch o {
	case OutcomeNone, OutcomeRetry, OutcomeRepost, OutcomeGiveUp:
		return true
	}
	return false
}
