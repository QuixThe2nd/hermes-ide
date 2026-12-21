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
}

// Until is the timed barrier to install, or zero to judge this turn.
// A zero deadline means released (timeout or manual unwait). Retain it
// until the worker retires, even if the wall clock moves backwards.
type GoalHold struct {
	Until     float64            `json:"until"`
	Deadlines map[string]float64 `json:"deadlines"`
}

// DecideGoalHold waits for the last outstanding result, not the first drop
// in live count. New work gets its own allowance even beside a stale worker.
func DecideGoalHold(req GoalHoldRequest) (GoalHold, error) {
	capAt := req.Now + req.Limit
	if req.Now <= 0 || req.Limit <= 0 || math.IsInf(capAt, 0) || math.IsNaN(capAt) {
		return GoalHold{}, errors.New("invalid goal hold clock or limit")
	}
	plan := GoalHold{Deadlines: make(map[string]float64, len(req.Live))}
	for _, id := range req.Live {
		if id == "" {
			return GoalHold{}, errors.New("missing delegation id")
		}
		deadline, known := req.Deadlines[id]
		if !known {
			deadline = capAt
		} else if deadline < 0 || math.IsNaN(deadline) || math.IsInf(deadline, 0) {
			return GoalHold{}, errors.New("invalid delegation deadline")
		}
		if deadline <= req.Now {
			plan.Deadlines[id] = 0
			continue
		}
		plan.Deadlines[id] = deadline
		plan.Until = max(plan.Until, deadline)
	}
	return plan, nil
}
