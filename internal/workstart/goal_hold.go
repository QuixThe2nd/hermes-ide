package workstart

import (
	"errors"
	"math"
)

// GoalHoldRequest is a snapshot of one parent's detached work. All times
// are Unix seconds, as in the goal's persisted wait barrier.
type GoalHoldRequest struct {
	Live      []string           `json:"live"`
	Now       float64            `json:"now"`
	Limit     float64            `json:"limit"`
	Deadlines map[string]float64 `json:"deadlines"`
	// Last observed work, not the time the registry was queried.
	Progress map[string]float64 `json:"progress,omitempty"`
	GoalID   string             `json:"goal_id,omitempty"`
	Events   []GoalResult       `json:"events,omitempty"`
	Handled  []string           `json:"handled,omitempty"`
	// Work dispatched before this goal existed. Its result may have been
	// queued before the goal could be stamped on it.
	Adopted []string `json:"adopted,omitempty"`
}

// GoalResult is the identity carried by the parent turn, not its text.
// A task failure notice shares its batch ID with a later terminal result.
type GoalResult struct {
	GoalID       string `json:"goal_id"`
	DelegationID string `json:"delegation_id"`
	Interim      bool   `json:"task_failure_notice,omitempty"`
}

// Until is the timed barrier to install. Ignore means the turn brought
// only interim, unrelated or already handled events: never judge it.
// A zero deadline means released (timeout or manual unwait). Retain it
// until the worker retires, even if the wall clock moves backwards.
type GoalHold struct {
	Until     float64            `json:"until"`
	Deadlines map[string]float64 `json:"deadlines"`
	Handled   []string           `json:"handled"`
	Ignore    bool               `json:"ignore"`
}

// Record receipts before evaluating the live snapshot: publication can
// race finalization in either direction. Retain IDs for this goal's lifetime
// so even a replay after registry eviction cannot consume another turn.
func (plan *GoalHold) reconcile(req GoalHoldRequest) map[string]bool {
	// Append must not overwrite spare capacity in the caller's snapshot.
	plan.Handled = req.Handled[:len(req.Handled):len(req.Handled)]
	if len(req.Handled) == 0 && len(req.Events) == 0 {
		return nil
	}
	seen := make(map[string]bool, len(req.Handled)+len(req.Events))
	for _, id := range req.Handled {
		seen[id] = true
	}
	adopted := make(map[string]bool, len(req.Adopted))
	for _, id := range req.Adopted {
		adopted[id] = true
	}
	plan.Ignore = len(req.Events) > 0
	for _, event := range req.Events {
		id := event.DelegationID
		// Adoption only fills in a missing owner; it never overrides one.
		owned := event.GoalID == req.GoalID || event.GoalID == "" && adopted[id]
		if event.Interim || req.GoalID == "" || !owned || id == "" || seen[id] {
			continue
		}
		plan.Ignore = false
		seen[id] = true
		plan.Handled = append(plan.Handled, id)
	}
	return seen
}

// waitDeadline is when a wait starting now must end, whatever happens.
func waitDeadline(now, limit float64) (float64, error) {
	end := now + limit
	if now <= 0 || limit <= 0 || math.IsInf(end, 0) || math.IsNaN(end) {
		return 0, errors.New("invalid goal hold clock or limit")
	}
	return end, nil
}

// DecideGoalHold waits for the last outstanding result, not the first drop
// in live count. New work gets its own allowance even beside a stale worker.
func DecideGoalHold(req GoalHoldRequest) (GoalHold, error) {
	capAt, err := waitDeadline(req.Now, req.Limit)
	if err != nil {
		return GoalHold{}, err
	}
	plan := GoalHold{Deadlines: make(map[string]float64, len(req.Live))}
	handled := plan.reconcile(req)
	for _, id := range req.Live {
		if id == "" {
			return GoalHold{}, errors.New("missing delegation id")
		}
		if handled[id] {
			continue
		}
		deadline, known := req.Deadlines[id]
		if !known {
			deadline = capAt
		} else if deadline < 0 || math.IsNaN(deadline) || math.IsInf(deadline, 0) {
			return GoalHold{}, errors.New("invalid delegation deadline")
		}
		// Sample before expiring: the last turn can predate both the work
		// and the old deadline. Never substitute poll time for activity.
		if stamp := req.Progress[id]; deadline > 0 && stamp > 0 && stamp <= req.Now {
			deadline = max(deadline, stamp+req.Limit)
		}
		if deadline <= req.Now {
			plan.Deadlines[id] = 0
			continue
		}
		plan.Deadlines[id] = deadline
		plan.Until = max(plan.Until, deadline)
	}
	// A scoped deadline belongs to an outstanding result, not just a
	// process. Registry eviction or a restart cannot acknowledge it. Keep
	// its original expiry, never a fresh allowance for an absent worker.
	if req.GoalID != "" {
		for id, deadline := range req.Deadlines {
			if _, live := plan.Deadlines[id]; live || handled[id] || id == "count-only" {
				continue
			}
			if id == "" || deadline < 0 || math.IsNaN(deadline) || math.IsInf(deadline, 0) {
				return GoalHold{}, errors.New("invalid pending delegation")
			}
			if deadline > req.Now {
				plan.Deadlines[id] = deadline
				plan.Until = max(plan.Until, deadline)
			}
		}
	}
	return plan, nil
}
