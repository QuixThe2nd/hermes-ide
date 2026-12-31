// Package goalwake decides what the gateway does with a parked /goal: start the
// continuation turn because the wait has ended, park the goal again on
// delegated work that is still running, or leave it for a later pass.
//
// gateway/goal_wake.py gathers the facts on every pass of the gateway's wakeup
// loop and applies the answer. The goal stays parked until its turn launches,
// so "wait" never loses a wake: the next pass asks again.
package goalwake

import (
	"errors"
	"fmt"
	"math"
	"slices"
)

// Action is what the gateway does with one goal.
type Action string

const (
	// Wake starts one continuation turn in the goal's chat.
	Wake Action = "wake"
	// Park keeps the goal parked until its delegated workers are due.
	Park Action = "park"
	// Wait leaves the goal as it is until the next pass.
	Wait Action = "wait"
)

// A refused turn is offered again after 15 s, then 30 s, 60 s and so on. The
// first value is one pass of the gateway's wakeup loop.
const (
	firstRetrySeconds = 15
	maxRetrySeconds   = 300
)

// Memory is what one goal's earlier passes left behind. The gateway keeps it
// for as long as the same wait lasts and hands it back unread, except that it
// stamps RefusedAt when a turn it started was refused.
type Memory struct {
	HeldSince      float64 `json:"held_since"`
	RefusedAt      float64 `json:"refused_at"`
	CountedRefusal float64 `json:"counted_refusal"`
	Refusals       int     `json:"refusals"`
}

// Goal is one parked goal and what the gateway knows about it.
type Goal struct {
	Key string `json:"key"`
	// Busy: a turn is running in the goal's chat.
	Busy   bool       `json:"busy"`
	Stored StoredGoal `json:"stored"`
	// PIDAlive tells whether the pid the goal waits for exists.
	PIDAlive bool `json:"pid_alive"`
	// Workers maps each delegation that still runs for the goal to the time of
	// its last progress, or 0 when that is unknown.
	Workers map[string]float64 `json:"workers"`
	Memory  Memory             `json:"memory"`
}

// Request is one pass over a profile's parked goals.
type Request struct {
	Now float64 `json:"now"`
	// MaxHoldSeconds bounds every wait that has no end of its own: for a
	// process, for a worker, and for a turn or a gateway that should resume the
	// goal, so a lost one cannot strand it.
	MaxHoldSeconds float64  `json:"max_hold_seconds"`
	Gateways       Gateways `json:"gateways"`
	// Queued has the chat key of every background result that waits in the
	// queue.
	Queued    []string  `json:"queued"`
	Processes []Process `json:"processes"`
	Goals     []Goal    `json:"goals"`
}

// Decision answers one goal.
type Decision struct {
	Key    string `json:"key"`
	Action Action `json:"action"`
	Reason string `json:"reason"`
	Memory Memory `json:"memory"`
	// Next replaces the stored wait: at once to park the goal, or when its turn
	// launches to wake it.
	Next *Barrier  `json:"next,omitempty"`
	Turn *TurnPlan `json:"turn,omitempty"`
}

// Response holds one decision per requested goal, in order.
type Response struct {
	Goals []Decision `json:"goals"`
}

// Decide answers every goal of one pass.
func Decide(req Request) (Response, error) {
	if !(req.Now > 0) || !(req.MaxHoldSeconds > 0) {
		return Response{}, errors.New("now and max_hold_seconds must be positive")
	}
	resp := Response{Goals: make([]Decision, 0, len(req.Goals))}
	for i, goal := range req.Goals {
		if goal.Key == "" {
			return Response{}, fmt.Errorf("goal %d has no key", i)
		}
		decision, err := req.decide(goal)
		if err != nil {
			return Response{}, fmt.Errorf("goal %s: %w", goal.Key, err)
		}
		resp.Goals = append(resp.Goals, decision)
	}
	return resp, nil
}

func (req Request) decide(goal Goal) (Decision, error) {
	memory := goal.Memory
	if memory.RefusedAt > memory.CountedRefusal {
		memory.CountedRefusal = memory.RefusedAt
		memory.Refusals++
	}
	answer := func(action Action, reason string, next *Barrier) (Decision, error) {
		return Decision{Key: goal.Key, Action: action, Reason: reason, Memory: memory, Next: next}, nil
	}
	wait := goal.Stored.Barrier
	process := wait.process(req.Processes)
	switch {
	case wait.holds(req.Now, req.MaxHoldSeconds, process, goal.PIDAlive):
		return answer(Wait, "the wait goes on", nil)
	case goal.Busy:
		return answer(Wait, "a turn is running in the chat", nil)
	}
	held, err := goal.Stored.heldByWorkers(req.Now, req.MaxHoldSeconds, goal.Workers)
	if err != nil {
		return Decision{}, err
	}
	if held != nil {
		return answer(Park, "delegated work is still running", held)
	}
	if goal.Stored.Origin == "automatic" {
		// A wake would be a forced turn on top of the one its delivery check may
		// grant. The turn that its work's own result starts is checked instead.
		return answer(Wait, "an automatic goal is never woken", nil)
	}
	owner := req.resumedElsewhere(goal, process)
	switch {
	case owner == "":
		memory.HeldSince = 0
	case memory.HeldSince == 0:
		memory.HeldSince = req.Now
	}
	if owner != "" && req.Now < memory.HeldSince+req.MaxHoldSeconds {
		return answer(Wait, owner, nil)
	}
	if req.Now < memory.CountedRefusal+retryDelay(memory.Refusals) {
		return answer(Wait, "the last turn was refused", nil)
	}
	return Decision{Key: goal.Key, Action: Wake, Reason: "the wait ended", Memory: memory,
		Next: wait.released(), Turn: wakeTurnPlan()}, nil
}

// resumedElsewhere names what will resume the goal without a wake, or "".
func (req Request) resumedElsewhere(goal Goal, process *Process) string {
	switch {
	case slices.Contains(req.Queued, goal.Key):
		return "a background result is about to start a turn"
	case process.startsTurn():
		return "the finished process is about to start a turn"
	case process == nil && goal.Stored.onProcess() && req.Gateways.another():
		return "another gateway may own the process"
	}
	return ""
}

func retryDelay(refusals int) float64 {
	if refusals <= 0 {
		return 0
	}
	return math.Min(firstRetrySeconds*math.Pow(2, float64(refusals-1)), maxRetrySeconds)
}
