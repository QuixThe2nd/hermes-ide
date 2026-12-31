package goalwake

import (
	"maps"
	"reflect"
	"testing"
)

func onClock(until float64) StoredGoal {
	return StoredGoal{ID: "g", Barrier: Barrier{Until: until, Since: now - 100}}
}

func onSession(id string, since float64) StoredGoal {
	return StoredGoal{ID: "g", Barrier: Barrier{Session: &id, Since: since}}
}

func onPID(pid int, since float64) StoredGoal {
	return StoredGoal{ID: "g", Barrier: Barrier{PID: &pid, Since: since}}
}

func TestWaitGoesOnUntilItsEnd(t *testing.T) {
	running := Process{ID: "ci", PID: 7, Status: "running"}
	matched, exited := running, running
	matched.WatchHit, exited.Status = true, "exited"
	for _, tc := range []struct {
		name     string
		stored   StoredGoal
		process  Process
		pidAlive bool
		want     Action
	}{
		{"clock before its end", onClock(now + 1), Process{}, false, Wait},
		{"clock at its end", onClock(now), Process{}, false, Wake},
		{"clock is not bounded", StoredGoal{Barrier: Barrier{Until: now + 1, Since: 1}}, Process{}, false, Wait},
		{"not parked at all", StoredGoal{}, Process{}, false, Wait},

		{"session runs", onSession("ci", now-1), running, false, Wait},
		{"session exited", onSession("ci", now-1), exited, false, Wake},
		{"session matched its pattern", onSession("ci", now-1), matched, false, Wake},
		{"session is gone from the registry", onSession("old", now-1), running, false, Wake},
		{"session at the bound", onSession("ci", now-maxHold), running, false, Wait},
		{"session outlived the bound", onSession("ci", now-maxHold-1), running, false, Wake},
		{"session with no recorded start", onSession("ci", 0), running, false, Wait},

		{"pid lives", onPID(7, now-1), Process{}, true, Wait},
		{"pid is gone", onPID(7, now-1), Process{}, false, Wake},
		{"pid outlived the bound", onPID(7, now-maxHold-1), Process{}, true, Wake},
		// A wait for a pid is a wait for its exit, whatever it prints.
		{"pid matched its pattern", onPID(7, now-1), matched, true, Wait},
	} {
		t.Run(tc.name, func(t *testing.T) {
			req := Request{Now: now, Processes: []Process{tc.process}}
			got := decide(t, req, Goal{Stored: tc.stored, PIDAlive: tc.pidAlive})
			if got.Action != tc.want {
				t.Fatalf("got %q (%s), want %q", got.Action, got.Reason, tc.want)
			}
		})
	}
}

func TestReusedPIDCountsForItsCurrentHolder(t *testing.T) {
	// The earlier holder still owes the chat its result. That is not the
	// process this goal waited for.
	registry := []Process{
		{ID: "earlier", PID: 7, Status: "exited", NotifyOnComplete: true},
		{ID: "current", PID: 7, Status: "exited"},
		{ID: "other", PID: 8, Status: "exited", NotifyOnComplete: true},
	}
	got := decide(t, Request{Now: now, Processes: registry}, Goal{Stored: onPID(7, now-1)})
	if got.Action != Wake {
		t.Fatalf("got %q: %s", got.Action, got.Reason)
	}
}

func TestLiveWorkersTakeOverAWaitThatEnded(t *testing.T) {
	timed, held, handled := onClock(now-1), onClock(now-1), onClock(now-1)
	held.DelegationHold, held.Deadlines = true, map[string]float64{"worker": now - 1}
	handled.Handled = []string{"worker"}
	pending := onClock(now - 1)
	pending.Deadlines = map[string]float64{"restarted": now + 40}
	for _, tc := range []struct {
		name    string
		stored  StoredGoal
		workers map[string]float64
		until   float64 // 0: the goal resumes
	}{
		{"first seen now", timed, map[string]float64{"worker": 0}, now + maxHold},
		{"progress extends a hold", held, map[string]float64{"worker": now - 60}, now - 60 + maxHold},
		{"no progress since the hold began", held, map[string]float64{"worker": 0}, 0},
		{"its result was seen", handled, map[string]float64{"worker": now}, 0},
		{"a restart lost the worker, not its deadline", pending, nil, now + 40},
		{"the last worker counts", pending, map[string]float64{"worker": 0}, now + maxHold},
	} {
		t.Run(tc.name, func(t *testing.T) {
			got := decide(t, Request{Now: now}, Goal{Stored: tc.stored, Workers: tc.workers})
			if tc.until == 0 {
				if got.Action != Wake {
					t.Fatalf("got %q: %s", got.Action, got.Reason)
				}
				return
			}
			if got.Action != Park || got.Next == nil {
				t.Fatalf("got %+v", got)
			}
			next := *got.Next
			if next.Until != tc.until || next.Since != now || !next.DelegationHold || *next.Reason != "delegations" {
				t.Fatalf("parked on %+v, want until %v", next, tc.until)
			}
			for id := range tc.workers {
				if next.Deadlines[id] == 0 {
					t.Fatalf("no deadline for %q in %v", id, next.Deadlines)
				}
			}
			// The new wait is held as it is, and ends the goal's park in turn.
			parked := Goal{Stored: StoredGoal{Barrier: next, ID: "g"}, Workers: tc.workers}
			if again := decide(t, Request{Now: now + 15}, parked); again.Action != Wait {
				t.Fatalf("the new wait was not kept: %+v", again)
			}
			if late := decide(t, Request{Now: tc.until}, parked); late.Action != Wake {
				t.Fatalf("stranded behind a silent worker: %+v", late)
			}
		})
	}
}

func TestResumedGoalKeepsNothingOfItsWait(t *testing.T) {
	reason, deadlines := "CI", map[string]float64{"a": now - 5, "b": 0}
	timed := onSession("ci", now-1)
	timed.Reason, timed.OnDelegations, timed.Deadlines = &reason, 2, deadlines
	held := onClock(now - 1)
	held.DelegationHold, held.Reason, held.Deadlines = true, &reason, deadlines
	for _, tc := range []struct {
		name   string
		stored StoredGoal
		want   map[string]float64
	}{
		{"nothing to remember", onClock(now), map[string]float64{}},
		{"deadlines of an unrelated wait stay", timed, deadlines},
		{"workers it waited for do not park it again", held, map[string]float64{"a": 0, "b": 0}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			got := decide(t, Request{Now: now}, Goal{Stored: tc.stored})
			if got.Action != Wake || got.Next == nil {
				t.Fatalf("got %+v", got)
			}
			if want := (Barrier{Deadlines: tc.want}); !reflect.DeepEqual(*got.Next, want) {
				t.Fatalf("left %+v, want %+v", *got.Next, want)
			}
		})
	}
	if !maps.Equal(deadlines, map[string]float64{"a": now - 5, "b": 0}) {
		t.Fatalf("the request was changed: %v", deadlines)
	}
}
