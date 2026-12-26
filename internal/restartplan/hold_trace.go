package restartplan

import "fmt"

// HoldStep is one event in the life of a single result, At seconds after
// the start of the trace.
type HoldStep struct {
	At float64 `json:"at"`
	// Event is "published", "accepted", or the DeliveryOutcome that settled
	// the result.
	Event string `json:"event"`
}

// TraceHold plays one result's life through a CompletionHoldLedger and
// reports after every step whether the result still holds a restart.
//
// The bound belongs to the sequence, not to one call: publication,
// acceptance and return each look right on their own while together they
// hold a restart far past it. The shared table therefore pins whole traces,
// and tests/gateway/test_restart_plan_contract.py plays the same ones
// through the Python twin.
func TraceHold(steps []HoldStep) ([]bool, error) {
	const id = "traced"
	var now float64
	ledger := newCompletionHoldLedger(func() float64 { return now })
	held := make([]bool, 0, len(steps))
	for _, step := range steps {
		now = step.At
		switch outcome := DeliveryOutcome(step.Event); outcome {
		case "published":
			ledger.Register(id)
		case "accepted":
			ledger.Accept(id)
		case "waiting": // nothing happened, only time passed
		case OutcomeDelivered, OutcomeDropped, OutcomeRetry,
			OutcomeDeferred, OutcomeTakeoverLost, OutcomeReturned:
			ledger.Settle(id, outcome)
		default:
			return nil, fmt.Errorf("restartplan: unknown hold event %q", step.Event)
		}
		held = append(held, ledger.LiveCount() > 0)
	}
	return held, nil
}
