package goalwake

import (
	"fmt"
	"slices"

	"github.com/QuixThe2nd/hermes-ide/internal/workstart"
)

// Barrier is the wait stored with a goal, under the names hermes_cli/goals.py
// stores it. At most one of PID, Session and Until is set.
type Barrier struct {
	PID     *int    `json:"waiting_on_pid"`
	Session *string `json:"waiting_on_session"`
	Until   float64 `json:"waiting_until"`
	// OnDelegations is how many delegations a wait for the clock was set for.
	// The first result to return starts a turn by itself, so it ends no wait
	// here.
	OnDelegations int     `json:"waiting_on_delegations"`
	Reason        *string `json:"waiting_reason"`
	Since         float64 `json:"waiting_since"`
	// DelegationHold: Until is when the last worker in Deadlines is due. A zero
	// deadline marks a worker the goal no longer waits for.
	DelegationHold bool               `json:"delegation_hold"`
	Deadlines      map[string]float64 `json:"delegation_deadlines"`
}

// StoredGoal is the part of a stored goal that its wait depends on.
type StoredGoal struct {
	Barrier
	ID string `json:"goal_id"`
	// Origin is "automatic" for a goal the gateway made out of a message.
	Origin string `json:"origin"`
	// Handled lists the delegations whose result the goal has already seen.
	Handled []string `json:"handled_delegations"`
}

// Process is one background process in this gateway's registry.
type Process struct {
	ID     string `json:"session_id"`
	PID    int    `json:"pid"`
	Status string `json:"status"`
	// WatchHit: the output matched the pattern the process is watched for.
	WatchHit         bool `json:"watch_hit"`
	NotifyOnComplete bool `json:"notify_on_complete"`
	// ResultRead: the agent already read the result itself, so none is sent.
	ResultRead bool `json:"result_read"`
	// ResultDelivered: a turn has already received the result.
	ResultDelivered bool `json:"result_delivered"`
}

func (p *Process) exited() bool { return p.Status == "exited" }

// startsTurn reports whether the finished process still has a result to
// deliver, which starts a turn in the chat that resumes the goal by itself.
func (p *Process) startsTurn() bool {
	return p != nil && p.exited() && p.NotifyOnComplete && !p.ResultRead && !p.ResultDelivered
}

// onProcess reports whether the goal waits for a process, not for the clock.
func (b Barrier) onProcess() bool { return b.PID != nil || b.Session != nil }

// process finds the process the goal waits for, or nil if this gateway did not
// start or recover it. The system reuses pids. The registry lists the running
// processes last, so the last holder of a pid is the current one.
func (b Barrier) process(registry []Process) *Process {
	for i := range slices.Backward(registry) {
		p := &registry[i]
		if b.Session != nil && *b.Session == p.ID || b.PID != nil && *b.PID == p.PID {
			return p
		}
	}
	return nil
}

// holds reports whether the wait goes on; a goal that is not parked has none
// that could end. A wait for a process ends when the process exits or, if it is
// watched, prints what it is watched for. It also ends after maxHold: a poller
// that outlives its work would park the goal for good.
func (b Barrier) holds(now, maxHold float64, p *Process, pidAlive bool) bool {
	switch {
	case !b.onProcess():
		return b.Until == 0 || now < b.Until
	case b.Since > 0 && now-b.Since > maxHold:
		return false
	case b.Session != nil:
		return p != nil && !p.exited() && !p.WatchHit
	}
	return pidAlive
}

// released is the goal's wait once the goal has resumed. The workers it was
// held for must not park it again.
func (b Barrier) released() *Barrier {
	next := Barrier{Deadlines: make(map[string]float64, len(b.Deadlines))}
	for id, deadline := range b.Deadlines {
		if b.DelegationHold {
			deadline = 0
		}
		next.Deadlines[id] = deadline
	}
	return &next
}

// heldByWorkers is the goal's wait for the delegations that still run, or nil
// when none can hold it. workers maps each to the time of its last progress.
func (g StoredGoal) heldByWorkers(now, maxHold float64, workers map[string]float64) (*Barrier, error) {
	live := make([]string, 0, len(workers))
	for id := range workers {
		live = append(live, id)
	}
	plan, err := workstart.DecideGoalHold(workstart.GoalHoldRequest{
		Live: live, Progress: workers, Now: now, Limit: maxHold,
		Deadlines: g.Deadlines, GoalID: g.ID, Handled: g.Handled,
	})
	if err != nil {
		return nil, fmt.Errorf("plan the wait for its workers: %w", err)
	}
	if plan.Until <= 0 {
		return nil, nil
	}
	reason := "delegations"
	return &Barrier{
		Until: plan.Until, Reason: &reason, Since: now, DelegationHold: true, Deadlines: plan.Deadlines,
	}, nil
}
