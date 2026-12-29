package workstart

import (
	"slices"
	"testing"
)

func TestGoalStopsWaitingOnlyForItsOwnSettledWork(t *testing.T) {
	for _, tc := range []struct {
		name    string
		goal    string
		unit    AdoptableDelegation
		settled bool
	}{
		{"returned to the waiting call", "goal",
			AdoptableDelegation{SessionID: "s", GoalID: "goal", Delivery: "inline"}, true},
		{"never to be delivered", "goal",
			AdoptableDelegation{SessionID: "s", GoalID: "goal", Delivery: "dropped"}, true},
		{"still outstanding", "goal",
			AdoptableDelegation{SessionID: "s", GoalID: "goal", Delivery: "pending"}, false},
		// The turn that received the event settles it, and must be judged.
		{"delivered as an event", "goal",
			AdoptableDelegation{SessionID: "s", GoalID: "goal", Delivery: "delivered"}, false},
		{"another goal's", "goal",
			AdoptableDelegation{SessionID: "s", GoalID: "previous", Delivery: "inline"}, false},
		{"returned before any goal", "goal",
			AdoptableDelegation{SessionID: "s", Delivery: "inline"}, false},
		{"another session's", "goal",
			AdoptableDelegation{SessionID: "other", GoalID: "goal", Delivery: "inline"}, false},
		{"no goal asking", "",
			AdoptableDelegation{SessionID: "s", Delivery: "inline"}, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			tc.unit.DelegationID = "unit"
			got, err := DecideGoalAdoption(GoalAdoptRequest{
				GoalID: tc.goal, Sessions: []string{"s"}, Now: 100, Limit: 30,
				Delegations: []AdoptableDelegation{tc.unit},
			})
			if err != nil || len(got.Deadlines) != 0 {
				t.Fatalf("started a wait: %+v, %v", got, err)
			}
			if slices.Contains(got.Settled, "unit") != tc.settled {
				t.Fatalf("settled %v, want %v", got.Settled, tc.settled)
			}
		})
	}
}

func TestSettledWorkNeedsAnIdentity(t *testing.T) {
	got, err := DecideGoalAdoption(GoalAdoptRequest{
		GoalID: "goal", Sessions: []string{"s"}, Now: 100, Limit: 30,
		Delegations: []AdoptableDelegation{{SessionID: "s", GoalID: "goal", Delivery: "inline"}},
	})
	if err == nil {
		t.Fatalf("settled work nobody can name: %+v", got)
	}
}

// A foreground wait is outstanding when its goal starts mid-turn, so the
// goal adopts it. How the wait ends decides who gets to judge the result.
func TestAdoptedForegroundWait(t *testing.T) {
	for _, tc := range []struct {
		name, delivery string
		until          float64
	}{
		{"returned within the turn", "inline", 0},
		{"given up on by the ledger", "dropped", 0},
		{"abandoned, still running", "pending", 130},
	} {
		t.Run(tc.name, func(t *testing.T) {
			req := adoptedHold(t, false)
			after, err := DecideGoalAdoption(GoalAdoptRequest{
				GoalID: "goal", Sessions: []string{"s"}, Now: 110, Limit: 30,
				Delegations: []AdoptableDelegation{
					{DelegationID: "early", SessionID: "s", GoalID: "goal", Delivery: tc.delivery},
				},
			})
			// Asking again each turn must not extend the original wait.
			if err != nil || len(after.Deadlines) != 0 {
				t.Fatalf("adopted the same work twice: %+v, %v", after, err)
			}
			req.Handled = after.Settled
			plan, err := DecideGoalHold(req)
			if err != nil || plan.Ignore || plan.Until != tc.until {
				t.Fatalf("held until %v, want %v: %+v, %v", plan.Until, tc.until, plan, err)
			}
			// Only a result that is still due may bring a turn to judge.
			req.Events = []GoalResult{{DelegationID: "early"}}
			plan, err = DecideGoalHold(req)
			if judged := !plan.Ignore; err != nil || judged != (tc.until != 0) || plan.Until != 0 {
				t.Fatalf("late event judged=%v: %+v, %v", judged, plan, err)
			}
		})
	}
}

// The usual foreground wait starts under a running goal. It is never
// stamped, so the goal learns of it only once the turn has given it up.
func TestWaitAbandonedUnderARunningGoal(t *testing.T) {
	ask := func(owner string, now float64) GoalAdoption {
		got, err := DecideGoalAdoption(GoalAdoptRequest{
			GoalID: "goal", Sessions: []string{"s"}, Now: now, Limit: 30,
			Delegations: []AdoptableDelegation{
				{DelegationID: "wait", SessionID: "s", GoalID: owner, Delivery: "pending"},
			},
		})
		if err != nil || len(got.Settled) != 0 {
			t.Fatalf("at %v: %+v, %v", now, got, err)
		}
		return got
	}
	req := GoalHoldRequest{
		GoalID: "goal", Adopted: []string{"wait"}, Now: 100, Limit: 30, Deadlines: ask("", 100).Deadlines,
	}
	plan, err := DecideGoalHold(req)
	if err != nil || plan.Until != 130 {
		t.Fatalf("abandoned wait did not hold its goal: %+v, %v", plan, err)
	}
	// Once it is the goal's, later turns cannot renew an expired wait.
	if again := ask("goal", 130); len(again.Deadlines) != 0 {
		t.Fatalf("renewed the wait: %+v", again)
	}
	req.Now, req.Deadlines = 130, plan.Deadlines
	if plan, err = DecideGoalHold(req); err != nil || plan.Until != 0 {
		t.Fatalf("expired wait still holds: %+v, %v", plan, err)
	}
}
