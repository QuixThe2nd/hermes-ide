package workstart

import "errors"

// AdoptableDelegation is one durable ledger row, as far as ownership goes.
type AdoptableDelegation struct {
	DelegationID string `json:"delegation_id"`
	SessionID    string `json:"session_id"`
	// GoalID was stamped at dispatch. Empty when no goal was active then.
	GoalID string `json:"goal_id"`
	// Delivery is the ledger's delivery_state. A row stays "pending" from
	// dispatch until an agent turn receives its result. "inline" is a result
	// the waiting call returned itself, so it never comes as an event.
	Delivery string `json:"delivery"`
}

// GoalAdoptRequest asks which existing work a goal takes over, as it starts
// and again after each turn: a wait the turn abandoned was never stamped.
// Sessions is the goal's session plus those it was compressed from: work
// dispatched before a rotation still answers to the same conversation.
type GoalAdoptRequest struct {
	GoalID      string                `json:"goal_id,omitempty"`
	Sessions    []string              `json:"sessions"`
	Delegations []AdoptableDelegation `json:"delegations"`
	Now         float64               `json:"now"`
	Limit       float64               `json:"limit"`
}

// GoalAdoption seeds the goal's deadlines. They keep the wait bounded even
// when no worker is left in memory to report progress.
type GoalAdoption struct {
	Deadlines map[string]float64 `json:"deadlines"`
	// Settled is the goal's own work that no later event will report: the
	// turn already has the result, or the ledger gave up delivering it.
	Settled []string `json:"settled,omitempty"`
}

// settled reports whether goal must stop waiting for this unit's event. A
// result sent as an event is not settled: its own turn still has to judge it.
func (unit AdoptableDelegation) settled(goal string) bool {
	if goal == "" || unit.GoalID != goal {
		return false
	}
	return unit.Delivery == "inline" || unit.Delivery == "dropped"
}

// DecideGoalAdoption hands a goal the outstanding work its own conversation
// dispatched without one. An automatic goal is created as the dispatching turn
// ends, so that work cannot name it yet, and a foreground wait names no goal
// because it normally returns within the turn. It also lists the goal's own
// work that has since settled, so that a wait which did return holds nothing.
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
		settled := unit.settled(req.GoalID)
		adoptable := unit.GoalID == "" && unit.Delivery == "pending"
		if !own[unit.SessionID] || !settled && !adoptable {
			continue
		}
		if unit.DelegationID == "" {
			return GoalAdoption{}, errors.New("missing delegation id")
		}
		if settled {
			adopted.Settled = append(adopted.Settled, unit.DelegationID)
			continue
		}
		adopted.Deadlines[unit.DelegationID] = deadline
	}
	return adopted, nil
}
