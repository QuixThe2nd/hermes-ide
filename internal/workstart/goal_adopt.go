package workstart

import "errors"

// AdoptableDelegation is one durable ledger row, as far as ownership goes.
type AdoptableDelegation struct {
	DelegationID string `json:"delegation_id"`
	SessionID    string `json:"session_id"`
	// GoalID was stamped at dispatch. Empty when no goal was active then.
	GoalID string `json:"goal_id"`
	// Delivery is the ledger's delivery_state. A row stays "pending" from
	// dispatch until an agent turn receives its result.
	Delivery string `json:"delivery"`
}

// GoalAdoptRequest asks which existing work a goal takes over as it starts.
// Sessions is the goal's session plus those it was compressed from: work
// dispatched before a rotation still answers to the same conversation.
type GoalAdoptRequest struct {
	Sessions    []string              `json:"sessions"`
	Delegations []AdoptableDelegation `json:"delegations"`
	Now         float64               `json:"now"`
	Limit       float64               `json:"limit"`
}

// GoalAdoption seeds the goal's deadlines. They keep the wait bounded even
// when no worker is left in memory to report progress.
type GoalAdoption struct {
	Deadlines map[string]float64 `json:"deadlines"`
}

// DecideGoalAdoption hands a starting goal the outstanding work its own
// conversation dispatched before the goal existed. An automatic goal is
// created as the dispatching turn ends, so that work cannot name it yet.
func DecideGoalAdoption(req GoalAdoptRequest) (GoalAdoption, error) {
	deadline, err := waitDeadline(req.Now, req.Limit)
	if err != nil {
		return GoalAdoption{}, err
	}
	own := make(map[string]bool, len(req.Sessions))
	for _, id := range req.Sessions {
		// A row without a session must not match a goal without one.
		own[id] = id != ""
	}
	adopted := GoalAdoption{Deadlines: make(map[string]float64)}
	for _, unit := range req.Delegations {
		if unit.GoalID != "" || unit.Delivery != "pending" || !own[unit.SessionID] {
			continue
		}
		if unit.DelegationID == "" {
			return GoalAdoption{}, errors.New("missing delegation id")
		}
		adopted.Deadlines[unit.DelegationID] = deadline
	}
	return adopted, nil
}
