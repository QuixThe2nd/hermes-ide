package workstart

import (
	"encoding/json"
	"maps"
	"math"
	"testing"
)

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
