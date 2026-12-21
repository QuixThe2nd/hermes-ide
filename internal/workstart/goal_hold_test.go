package workstart

import (
	"encoding/json"
	"maps"
	"math"
	"testing"
)

func TestCoalescedGoalResults(t *testing.T) {
	first := GoalResult{GoalID: "g", DelegationID: "first"}
	last := GoalResult{GoalID: "g", DelegationID: "last"}
	foreign := GoalResult{GoalID: "previous", DelegationID: "last"}
	interim := GoalResult{GoalID: "g", DelegationID: "last", Interim: true}
	for _, tc := range []struct {
		name    string
		events  []GoalResult
		handled []string
		ignore  bool
		wait    bool
	}{
		{"only interim", []GoalResult{interim}, nil, true, true},
		{"no owner", []GoalResult{{DelegationID: "last"}}, nil, true, true},
		{"no identity", []GoalResult{{GoalID: "g"}}, nil, true, true},
		{"old goal first", []GoalResult{foreign, first}, nil, false, true},
		{"partial with retry", []GoalResult{first, first}, nil, false, true},
		{"interim before terminal", []GoalResult{first, interim, last}, nil, false, false},
		{"terminal before interim", []GoalResult{last, interim, first}, nil, false, false},
		{"foreign beside retry", []GoalResult{first, foreign}, []string{"first"}, true, true},
		{"retry beside fresh", []GoalResult{first, last}, []string{"first"}, false, false},
		{"whole group replayed", []GoalResult{last, first}, []string{"first", "last"}, true, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			req := GoalHoldRequest{
				GoalID: "g", Live: []string{"first", "last"}, Now: 100, Limit: 20,
				Events: tc.events, Handled: tc.handled,
			}
			plan, err := DecideGoalHold(req)
			if err != nil || plan.Ignore != tc.ignore || (plan.Until > 0) != tc.wait {
				t.Fatalf("group decision: %+v, %v", plan, err)
			}
			req.Handled, req.Deadlines = plan.Handled, plan.Deadlines
			replay, err := DecideGoalHold(req)
			if err != nil || !replay.Ignore || !maps.Equal(plan.Deadlines, replay.Deadlines) {
				t.Fatalf("group replay changed decision: %+v, %v", replay, err)
			}
		})
	}
}

func TestGoalHoldSurvivesMissingRegistry(t *testing.T) {
	// The gateway can reload a parked goal before it restores either
	// completion. Delivery may then be split across several parent turns.
	first := GoalResult{GoalID: "g", DelegationID: "native"}
	last := GoalResult{GoalID: "g", DelegationID: "lane"}
	req := GoalHoldRequest{
		GoalID: "g", Now: 110, Limit: 30,
		Deadlines: map[string]float64{"native": 120, "lane": 125},
	}
	for _, step := range []struct {
		name   string
		events []GoalResult
		until  float64
		ignore bool
	}{
		{"idle before replay", nil, 125, false},
		{"first recovery", []GoalResult{first}, 125, false},
		{"foreign replay", []GoalResult{{GoalID: "old", DelegationID: "lane"}}, 125, true},
		{"retry", []GoalResult{first}, 125, true},
		{"last recovery", []GoalResult{last}, 0, false},
		{"duplicate", []GoalResult{last}, 0, true},
	} {
		req.Events = step.events
		plan, err := DecideGoalHold(req)
		if err != nil || plan.Ignore != step.ignore || plan.Until != step.until {
			t.Fatalf("%s: %+v, %v", step.name, plan, err)
		}
		if step.until == 0 && len(plan.Deadlines) != 0 {
			t.Fatalf("%s left a phantom hold: %+v", step.name, plan)
		}
		req.Handled, req.Deadlines = plan.Handled, plan.Deadlines
		req.Now++
	}
}

func TestLostResultHasBoundedWait(t *testing.T) {
	req := GoalHoldRequest{
		GoalID: "g", Now: 119, Limit: 30,
		Live: []string{"new"}, Deadlines: map[string]float64{"lost": 120, "released": 0},
	}
	plan, err := DecideGoalHold(req)
	if err != nil || plan.Until != 149 || plan.Deadlines["lost"] != 120 {
		t.Fatalf("new work replaced the lost result: %+v, %v", plan, err)
	}
	req.Deadlines = plan.Deadlines
	req.Now = 120
	req.Events = []GoalResult{{GoalID: "g", DelegationID: "new"}}
	plan, err = DecideGoalHold(req)
	if err != nil || plan.Ignore || plan.Until != 0 {
		t.Fatalf("lost result blocked fresh delivery past expiry: %+v, %v", plan, err)
	}
}

func TestDeliveryAfterRetirement(t *testing.T) {
	// After a restart a durable event can be the only surviving record.
	event := GoalResult{GoalID: "goal", DelegationID: "retired"}
	req := GoalHoldRequest{GoalID: event.GoalID, Events: []GoalResult{event}, Now: 100, Limit: 30}
	plan, err := DecideGoalHold(req)
	if err != nil || plan.Ignore || plan.Until != 0 {
		t.Fatalf("lost recovered result: %+v, %v", plan, err)
	}
	req.Handled = plan.Handled
	replay, err := DecideGoalHold(req)
	if err != nil || !replay.Ignore {
		t.Fatalf("retried recovered result: %+v, %v", replay, err)
	}
}

func TestResultDoesNotRefreshOrReleaseSibling(t *testing.T) {
	req := GoalHoldRequest{
		GoalID: "goal", Now: 140, Limit: 30,
		Live:      []string{"finishing", "stale", "active", "new"},
		Deadlines: map[string]float64{"finishing": 166, "stale": 139, "active": 140},
		Progress:  map[string]float64{"finishing": 140, "active": 139},
		Events:    []GoalResult{{GoalID: "goal", DelegationID: "finishing"}},
	}
	plan, err := DecideGoalHold(req)
	want := map[string]float64{"stale": 0, "active": 169, "new": 170}
	if err != nil || plan.Ignore || plan.Until != 170 || !maps.Equal(plan.Deadlines, want) {
		t.Fatalf("partial result changed siblings: %+v, %v", plan, err)
	}
	// Processing an event can race finalization. Even a later progress
	// sample cannot put that same unit back on the wait list.
	req.Now = 170
	req.Handled, req.Deadlines = plan.Handled, plan.Deadlines
	req.Events = nil
	req.Progress["finishing"] = 169
	plan, err = DecideGoalHold(req)
	if err != nil || plan.Ignore || plan.Until != 0 {
		t.Fatalf("stale release blocked by a handled event: %+v, %v", plan, err)
	}
}

func TestGoalHoldFanOut(t *testing.T) {
	var deadlines map[string]float64
	for _, step := range []struct {
		name  string
		now   float64
		live  []string
		until float64
	}{
		{"idle", 99, nil, 0},
		{"dispatch", 100, []string{"lane", "native"}, 130},
		{"repeat", 101, []string{"native", "lane"}, 130},
		{"first result", 115, []string{"native"}, 130},
		{"last result", 116, nil, 0},
	} {
		plan, err := DecideGoalHold(GoalHoldRequest{Live: step.live, Now: step.now, Limit: 30, Deadlines: deadlines})
		if err != nil || plan.Until != step.until {
			t.Fatalf("%s: plan = %+v, err = %v, want until %v", step.name, plan, err, step.until)
		}
		for _, id := range step.live {
			if plan.Deadlines[id] != step.until {
				t.Errorf("%s lost its original deadline: %v", id, plan)
			}
		}
		if len(plan.Deadlines) != len(step.live) {
			t.Errorf("retained finished children: %v", plan.Deadlines)
		}
		deadlines = plan.Deadlines
	}
}

func TestGoalHoldTimeoutSurvivesReload(t *testing.T) {
	req := GoalHoldRequest{Live: []string{"stuck"}, Now: 100.25, Limit: 10}
	for _, now := range []float64{100.25, 110.249, 110.25, 201} {
		req.Now = now
		plan, err := DecideGoalHold(req)
		if err != nil {
			t.Fatal(err)
		}
		if (plan.Until > 0) != (now < 110.25) {
			t.Fatalf("at %v got %+v", now, plan)
		}
		raw, err := json.Marshal(plan.Deadlines)
		if err != nil {
			t.Fatal(err)
		}
		req.Deadlines = nil
		if err = json.Unmarshal(raw, &req.Deadlines); err != nil {
			t.Fatal(err)
		}
	}
}

func TestGoalHoldOverlappingBatches(t *testing.T) {
	prior := map[string]float64{"old": 105, "returned": 109}
	req := GoalHoldRequest{Live: []string{"old", "new"}, Now: 103, Limit: 10, Deadlines: prior}
	plan, err := DecideGoalHold(req)
	if err != nil || plan.Until != 113 || !maps.Equal(plan.Deadlines, map[string]float64{"old": 105, "new": 113}) {
		t.Fatalf("overlap: %+v, %v", plan, err)
	}
	// A stale sibling must neither block the result nor exempt fresh work.
	req.Now, req.Live, req.Deadlines = 106, []string{"old"}, plan.Deadlines
	plan, err = DecideGoalHold(req)
	if err != nil || plan.Until != 0 {
		t.Fatalf("fresh child returned: %+v, %v", plan, err)
	}
	req.Live, req.Deadlines = []string{"old", "next"}, plan.Deadlines
	plan, err = DecideGoalHold(req)
	if err != nil || plan.Until != 116 || !maps.Equal(plan.Deadlines, map[string]float64{"old": 0, "next": 116}) {
		t.Fatalf("new dispatch beside stale child: %+v, %v", plan, err)
	}
}

func TestGoalHoldKeepsDeadlineAcrossClockCorrection(t *testing.T) {
	req := GoalHoldRequest{Live: []string{"a"}, Now: 100, Limit: 30}
	initial, err := DecideGoalHold(req)
	if err != nil {
		t.Fatal(err)
	}
	for _, now := range []float64{80, 115, 130} {
		req.Now, req.Deadlines = now, initial.Deadlines
		plan, err := DecideGoalHold(req)
		if err != nil || (plan.Until != 0) != (now < 130) {
			t.Fatalf("at %v: %+v, %v", now, plan, err)
		}
		initial = plan
	}
}

func TestReleasedWorkersStayReleasedAfterClockRollback(t *testing.T) {
	req := GoalHoldRequest{
		Live: []string{"expired", "unwait"}, Now: 100, Limit: 30,
		Deadlines: map[string]float64{"expired": 99, "unwait": 0},
	}
	plan, err := DecideGoalHold(req)
	if err != nil || plan.Until != 0 {
		t.Fatalf("released workers blocked judging: %+v, %v", plan, err)
	}
	// Restoring a goal with a slower wall clock must not resurrect either
	// hold. A replacement worker is still entitled to its own allowance.
	req.Now, req.Deadlines = 80, plan.Deadlines
	req.Live = append(req.Live, "replacement")
	plan, err = DecideGoalHold(req)
	if err != nil || plan.Until != 110 {
		t.Fatalf("new work did not park: %+v, %v", plan, err)
	}
	req.Now, req.Deadlines, req.Live = 81, plan.Deadlines, req.Live[:2]
	plan, err = DecideGoalHold(req)
	if err != nil || plan.Until != 0 {
		t.Fatalf("completed replacement revived old holds: %+v, %v", plan, err)
	}
}

func TestGoalHoldRejectsUnboundedTimers(t *testing.T) {
	for _, req := range []GoalHoldRequest{
		{Now: math.NaN(), Limit: 30},
		{Now: math.MaxFloat64, Limit: math.MaxFloat64},
		{Now: 100, Limit: 30, Live: []string{"a"}, Deadlines: map[string]float64{"a": math.Inf(1)}},
	} {
		if plan, err := DecideGoalHold(req); err == nil {
			t.Errorf("unbounded timer accepted for %+v: %+v", req, plan)
		}
	}
}

func TestGoalHoldProgressIsLocalToLiveWorker(t *testing.T) {
	req := GoalHoldRequest{
		Live:  []string{"busy", "quiet", "released", "new"},
		Now:   119,
		Limit: 20,
		Deadlines: map[string]float64{
			"busy":     120,
			"quiet":    120,
			"released": 0,
			"returned": 125,
		},
		Progress: map[string]float64{
			"busy":     116,
			"released": 117,
			"returned": 118,
			"new":      110,
		},
	}
	plan, err := DecideGoalHold(req)
	if err != nil {
		t.Fatal(err)
	}
	want := map[string]float64{"busy": 136, "quiet": 120, "released": 0, "new": 139}
	if plan.Until != want["new"] || !maps.Equal(plan.Deadlines, want) {
		t.Fatalf("independent allowances: %+v, want %v", plan, want)
	}

	// A later dispatch finished first. The untouched worker expires even
	// while its sibling advances, and manual release survives both turns.
	req.Live = []string{"busy", "quiet", "released"}
	req.Now, req.Deadlines = 121, plan.Deadlines
	req.Progress["busy"] = 120.5
	plan, err = DecideGoalHold(req)
	if err != nil {
		t.Fatal(err)
	}
	want = map[string]float64{"busy": 140.5, "quiet": 0, "released": 0}
	if plan.Until != want["busy"] || !maps.Equal(plan.Deadlines, want) {
		t.Fatalf("after first completion: %+v, want %v", plan, want)
	}
	req.Live = []string{"quiet", "released"}
	req.Now, req.Deadlines = 122, plan.Deadlines
	req.Progress["quiet"] = 122
	plan, err = DecideGoalHold(req)
	if err != nil || plan.Until != 0 {
		t.Fatalf("last healthy worker finished: %+v, %v", plan, err)
	}
}

func TestGoalHoldUnreliableProgress(t *testing.T) {
	// A skewed file clock must not create a rolling lease at every poll.
	// A missing, older or invalid observation must not shorten one either.
	for _, stamp := range []float64{0, -1, 99, 1000, math.NaN(), math.Inf(1)} {
		req := GoalHoldRequest{
			Live:      []string{"worker"},
			Limit:     30,
			Deadlines: map[string]float64{"worker": 130},
			Progress:  map[string]float64{"worker": stamp},
		}
		for _, now := range []float64{115, 129.99, 130} {
			req.Now = now
			plan, err := DecideGoalHold(req)
			if err != nil {
				t.Fatal(err)
			}
			want := 130.0
			if now >= want {
				want = 0
			}
			if plan.Until != want {
				t.Fatalf("progress %v at %v: got %+v, want %v", stamp, now, plan, want)
			}
			req.Deadlines = plan.Deadlines
		}
	}
}

func TestProgressSurvivesSparseTurnsAndLostEvidence(t *testing.T) {
	// The registry only has the latest sample. Multiple idle windows may
	// pass between turns even though the worker has been active throughout.
	req := GoalHoldRequest{
		Live:      []string{"backend"},
		Limit:     1800,
		Deadlines: map[string]float64{"backend": 2800},
		Now:       8500,
		Progress:  map[string]float64{"backend": 8400},
	}
	plan, err := DecideGoalHold(req)
	if err != nil || plan.Until != 10200 {
		t.Fatalf("sparse turn: %+v, %v", plan, err)
	}

	// The transcript disappears before the next check. The persisted
	// renewal still protects this worker, but only up to its own expiry.
	req.Progress = nil
	for _, now := range []float64{9000, 10199, 10200} {
		req.Now, req.Deadlines = now, plan.Deadlines
		plan, err = DecideGoalHold(req)
		if err != nil || (plan.Until > 0) != (now < 10200) {
			t.Fatalf("missing transcript at %v: %+v, %v", now, plan, err)
		}
	}
}
