package workstart

import (
	"maps"
	"math"
	"testing"
)

func TestGoalAdoptsOnlyItsOwnOutstandingWork(t *testing.T) {
	for _, tc := range []struct {
		name  string
		unit  AdoptableDelegation
		adopt bool
	}{
		{"dispatched before the goal", AdoptableDelegation{SessionID: "current", Delivery: "pending"}, true},
		{"dispatched before compression", AdoptableDelegation{SessionID: "compressed", Delivery: "pending"}, true},
		{"another goal", AdoptableDelegation{SessionID: "current", GoalID: "previous", Delivery: "pending"}, false},
		{"another session", AdoptableDelegation{SessionID: "other", Delivery: "pending"}, false},
		{"no session", AdoptableDelegation{Delivery: "pending"}, false},
		{"already delivered", AdoptableDelegation{SessionID: "current", Delivery: "delivered"}, false},
		{"given up on", AdoptableDelegation{SessionID: "current", Delivery: "dropped"}, false},
		{"unknown delivery", AdoptableDelegation{SessionID: "current"}, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			tc.unit.DelegationID = "unit"
			want := map[string]float64{}
			if tc.adopt {
				want["unit"] = 130
			}
			// A goal without a session yet lists an empty one.
			got, err := DecideGoalAdoption(GoalAdoptRequest{
				Sessions: []string{"current", "compressed", ""}, Now: 100, Limit: 30,
				Delegations: []AdoptableDelegation{tc.unit},
			})
			if err != nil || !maps.Equal(got.Deadlines, want) {
				t.Fatalf("adopted %v, %v; want %v", got.Deadlines, err, want)
			}
		})
	}
}

func TestGoalAdoptionRejectsUnboundedOrUnnamedWork(t *testing.T) {
	unnamed := []AdoptableDelegation{{SessionID: "s", Delivery: "pending"}}
	for _, req := range []GoalAdoptRequest{
		{Now: 100},
		{Limit: 30},
		{Now: math.NaN(), Limit: 30},
		{Now: math.MaxFloat64, Limit: math.MaxFloat64},
		{Now: 100, Limit: 30, Sessions: []string{"s"}, Delegations: unnamed},
	} {
		if got, err := DecideGoalAdoption(req); err == nil {
			t.Errorf("accepted %+v: %+v", req, got)
		}
	}
}

// adoptedHold is the first hold a goal computes after adopting "early", as
// the dispatching turn ends. live says whether a worker is still in memory.
func adoptedHold(t *testing.T, live bool) GoalHoldRequest {
	t.Helper()
	adopted, err := DecideGoalAdoption(GoalAdoptRequest{
		Sessions: []string{"s"}, Now: 100, Limit: 30,
		Delegations: []AdoptableDelegation{{DelegationID: "early", SessionID: "s", Delivery: "pending"}},
	})
	if err != nil {
		t.Fatal(err)
	}
	req := GoalHoldRequest{
		GoalID: "goal", Adopted: []string{"early"}, Now: 100, Limit: 30, Deadlines: adopted.Deadlines,
	}
	if live {
		req.Live = []string{"early"}
	}
	plan, err := DecideGoalHold(req)
	if err != nil || plan.Ignore || plan.Until != 130 {
		t.Fatalf("goal did not wait for adopted work: %+v, %v", plan, err)
	}
	req.Deadlines, req.Now = plan.Deadlines, 110
	return req
}

func TestAdoptedResultReleasesItsGoalOnce(t *testing.T) {
	for _, tc := range []struct {
		name string
		live bool
		// Empty when the result was queued before the goal existed.
		owner string
	}{
		{"queued before the goal", true, ""},
		{"finished under the goal", true, "goal"},
		{"queued before the goal, recovered", false, ""},
		{"recovered with its owner", false, "goal"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			req := adoptedHold(t, tc.live)
			req.Events = []GoalResult{{DelegationID: "early", GoalID: tc.owner}}
			plan, err := DecideGoalHold(req)
			if err != nil || plan.Ignore || plan.Until != 0 {
				t.Fatalf("adopted result did not release its goal: %+v, %v", plan, err)
			}
			req.Handled, req.Deadlines = plan.Handled, plan.Deadlines
			replay, err := DecideGoalHold(req)
			if err != nil || !replay.Ignore || replay.Until != 0 {
				t.Fatalf("replayed result would judge again: %+v, %v", replay, err)
			}
		})
	}
}

func TestAdoptionNeverClaimsOtherEvents(t *testing.T) {
	for name, event := range map[string]GoalResult{
		"another goal's result": {DelegationID: "early", GoalID: "previous"},
		"unowned and unknown":   {DelegationID: "stranger"},
		"interim notice":        {DelegationID: "early", Interim: true},
		"no identity":           {},
	} {
		t.Run(name, func(t *testing.T) {
			req := adoptedHold(t, true)
			req.Events = []GoalResult{event}
			plan, err := DecideGoalHold(req)
			if err != nil || !plan.Ignore || plan.Until != 130 || len(plan.Handled) != 0 {
				t.Fatalf("event consumed the adopted wait: %+v, %v", plan, err)
			}
		})
	}
	// Adoption belongs to a goal; a request without one owns nothing.
	req := GoalHoldRequest{Now: 100, Limit: 30, Adopted: []string{"early"},
		Events: []GoalResult{{DelegationID: "early"}}}
	if plan, err := DecideGoalHold(req); err != nil || !plan.Ignore || len(plan.Handled) != 0 {
		t.Fatalf("goalless request claimed a result: %+v, %v", plan, err)
	}
}

func TestAdoptedWaitIsBounded(t *testing.T) {
	for _, live := range []bool{true, false} {
		req := adoptedHold(t, live)
		req.Now = 130
		plan, err := DecideGoalHold(req)
		if err != nil || plan.Ignore || plan.Until != 0 {
			t.Fatalf("live=%v: stuck work still holds its goal: %+v, %v", live, plan, err)
		}
		// The late result is still this goal's, so its turn is judged.
		req.Now, req.Deadlines = 500, plan.Deadlines
		req.Events = []GoalResult{{DelegationID: "early"}}
		if plan, err = DecideGoalHold(req); err != nil || plan.Ignore || plan.Until != 0 {
			t.Fatalf("live=%v: late result was not judged: %+v, %v", live, plan, err)
		}
	}
}
