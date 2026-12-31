package goalwake

import (
	"fmt"
	"math"
	"testing"
)

const (
	now     = 10_000.0
	maxHold = 1800.0
)

func decide(t *testing.T, req Request, goal Goal) Decision {
	t.Helper()
	goal.Key = "sid"
	req.MaxHoldSeconds, req.Goals = maxHold, []Goal{goal}
	resp, err := Decide(req)
	if err != nil {
		t.Fatalf("Decide: %v", err)
	}
	if len(resp.Goals) != 1 || resp.Goals[0].Key != "sid" || resp.Goals[0].Reason == "" {
		t.Fatalf("answer does not match the goal: %+v", resp.Goals)
	}
	return resp.Goals[0]
}

// beside is what a gateway sees without and with an older one beside it.
var beside = map[bool]Gateways{false: {Me: 1, Recorded: 1}, true: {Me: 1, Recorded: 2}}

func TestTimedWait(t *testing.T) {
	live := map[string]float64{"worker": now - 5}
	cases := []struct {
		name   string
		queued []string
		goal   Goal
		want   Action
	}{
		{"nothing in the way", nil, Goal{}, Wake},
		{"busy chat", nil, Goal{Busy: true}, Wait},
		{"live workers", nil, Goal{Workers: live}, Park},
		{"a busy chat's goal is not touched", nil, Goal{Busy: true, Workers: live}, Wait},
		{"workers outrank a queued result", []string{"sid"}, Goal{Workers: live}, Park},
		{"queued result", []string{"other", "sid"}, Goal{}, Wait},
		{"queued result of another chat", []string{"other", ""}, Goal{}, Wake},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			// A gateway restart does not matter to a wait for the clock.
			tc.goal.Stored = onClock(now)
			for _, other := range []bool{false, true} {
				got := decide(t, Request{Now: now, Gateways: beside[other], Queued: tc.queued}, tc.goal)
				if got.Action != tc.want {
					t.Fatalf("other gateway %v: got %q (%s), want %q", other, got.Action, got.Reason, tc.want)
				}
			}
		})
	}
}

func TestAutomaticGoalIsNeverWoken(t *testing.T) {
	hold := onClock(now)
	hold.DelegationHold = true
	for name, stored := range map[string]StoredGoal{
		"workers": hold, "clock": onClock(now), "session": onSession("gone", now-1), "pid": onPID(7, now-1),
	} {
		t.Run(name, func(t *testing.T) {
			for origin, want := range map[string]Action{"automatic": Wait, "explicit": Wake} {
				stored.Origin = origin
				late := Request{Now: now + 2*maxHold}
				if got := decide(t, late, Goal{Stored: stored}); got.Action != want || got.Next != nil && want == Wait {
					t.Fatalf("%s goal: got %q (%s), want %q", origin, got.Action, got.Reason, want)
				}
				late.Now = now + 1
				working := Goal{Stored: stored, Workers: map[string]float64{"worker": now}}
				if got := decide(t, late, working); got.Action != Park {
					t.Fatalf("%s goal with a live worker: got %q (%s)", origin, got.Action, got.Reason)
				}
			}
		})
	}
}

func TestProcessWait(t *testing.T) {
	notifying := Process{ID: "ci", PID: 7, Status: "exited", NotifyOnComplete: true}
	with := func(change func(*Process)) []Process {
		p := notifying
		change(&p)
		return []Process{p}
	}
	cases := []struct {
		name         string
		registry     []Process
		alone, other Action // without and with another gateway process
	}{
		{"its result starts a turn", []Process{notifying}, Wait, Wait},
		{"nothing announces its end", with(func(p *Process) { p.NotifyOnComplete = false }), Wake, Wake},
		{"the agent read the result", with(func(p *Process) { p.ResultRead = true }), Wake, Wake},
		{"a turn received the result", with(func(p *Process) { p.ResultDelivered = true }), Wake, Wake},
		{"unknown to this gateway", with(func(p *Process) { p.ID, p.PID = "test", 8 }), Wake, Wait},
	}
	for _, tc := range cases {
		for by, stored := range map[string]StoredGoal{"session": onSession("ci", now), "pid": onPID(7, now)} {
			for other, want := range map[bool]Action{false: tc.alone, true: tc.other} {
				t.Run(fmt.Sprintf("%s/by %s/other gateway %v", tc.name, by, other), func(t *testing.T) {
					req := Request{Now: now, Gateways: beside[other], Processes: tc.registry}
					got := decide(t, req, Goal{Stored: stored})
					if got.Action != want {
						t.Fatalf("got %q (%s), want %q", got.Action, got.Reason, want)
					}
					req.Now += maxHold
					if late := decide(t, req, Goal{Stored: stored, Memory: got.Memory}); late.Action != Wake {
						t.Fatalf("stranded behind %q", late.Reason)
					}
				})
			}
		}
	}
}

func TestProcessThatRunsOnOwesNoResult(t *testing.T) {
	// It matched its pattern or outlived the bound: its exit is not awaited.
	matched := Process{ID: "ci", Status: "running", NotifyOnComplete: true, WatchHit: true}
	got := decide(t, Request{Now: now, Processes: []Process{matched}}, Goal{Stored: onSession("ci", now)})
	if got.Action != Wake {
		t.Fatalf("got %q: %s", got.Action, got.Reason)
	}
}

func TestHoldIsMeasuredFromTheFirstPassThatSawIt(t *testing.T) {
	queued, inQueue := Goal{Stored: onClock(now)}, []string{"sid"}
	first := decide(t, Request{Now: now, Queued: inQueue}, queued)
	queued.Memory = first.Memory
	second := decide(t, Request{Now: now + maxHold - 1, Queued: inQueue}, queued)
	if second.Action != Wait {
		t.Fatal("woke before the bound")
	}
	queued.Memory = second.Memory
	if last := decide(t, Request{Now: now + maxHold, Queued: inQueue}, queued); last.Action != Wake {
		t.Fatalf("still %q at the bound: %s", last.Action, last.Reason)
	}
	queued.Busy = true
	if busy := decide(t, Request{Now: now + maxHold, Queued: inQueue}, queued); busy.Action != Wait {
		t.Fatal("the bound started a second turn in a busy chat")
	}
	delivered := decide(t, Request{Now: now + 15}, Goal{Stored: onClock(now), Memory: first.Memory})
	if delivered.Action != Wake || delivered.Memory.HeldSince != 0 {
		t.Fatalf("an old hold outlived its cause: %+v", delivered)
	}
}

func TestRefusedTurnsBackOffAndStayBounded(t *testing.T) {
	at, memory, previous := now, Memory{}, 0.0
	resume := func(at float64, memory Memory) Decision {
		return decide(t, Request{Now: at}, Goal{Stored: onClock(now), Memory: memory})
	}
	for refusal := 1; refusal <= 2000; refusal++ {
		memory.RefusedAt = at
		refused := resume(at, memory)
		again := resume(at, refused.Memory)
		if refused.Action != Wait || again.Memory.Refusals != refusal {
			t.Fatalf("refusal %d: action %q, counted %d", refusal, refused.Action, again.Memory.Refusals)
		}
		delay := retryDelay(refusal)
		if delay < previous || delay > maxRetrySeconds {
			t.Fatalf("refusal %d: delay %v after %v", refusal, delay, previous)
		}
		if early := resume(at+delay-0.5, again.Memory); early.Action != Wait {
			t.Fatalf("refusal %d: offered again before its delay", refusal)
		}
		at, memory, previous = at+delay, again.Memory, delay
		if due := resume(at, memory); due.Action != Wake {
			t.Fatalf("refusal %d: %q once the delay is over", refusal, due.Action)
		}
	}
	if previous != maxRetrySeconds {
		t.Fatalf("delay settled at %v, want %v", previous, maxRetrySeconds)
	}
}

func TestGoalsAreAnsweredIndependentlyAndInOrder(t *testing.T) {
	resp, err := Decide(Request{Now: now, MaxHoldSeconds: maxHold, Goals: []Goal{
		{Key: "a", Stored: onClock(now), Busy: true},
		{Key: "b", Stored: onClock(now)},
		{Key: "c", Stored: onClock(now), Workers: map[string]float64{"worker": 0}},
	}})
	if err != nil {
		t.Fatal(err)
	}
	want := []Decision{{Key: "a", Action: Wait}, {Key: "b", Action: Wake}, {Key: "c", Action: Park}}
	if len(resp.Goals) != len(want) {
		t.Fatalf("%d answers for %d goals", len(resp.Goals), len(want))
	}
	for i, got := range resp.Goals {
		if got.Key != want[i].Key || got.Action != want[i].Action {
			t.Fatalf("answer %d = %+v, want %+v", i, got, want[i])
		}
	}
}

func TestDecideRejectsUnusableRequests(t *testing.T) {
	for name, req := range map[string]Request{
		"no clock":    {MaxHoldSeconds: maxHold},
		"NaN clock":   {Now: math.NaN(), MaxHoldSeconds: maxHold},
		"no bound":    {Now: now},
		"unnamed key": {Now: now, MaxHoldSeconds: maxHold, Goals: []Goal{{}}},
		"unnamed worker": {Now: now, MaxHoldSeconds: maxHold, Goals: []Goal{
			{Key: "sid", Stored: onClock(now), Workers: map[string]float64{"": 0}},
		}},
	} {
		if resp, err := Decide(req); err == nil {
			t.Errorf("%s: answered %+v", name, resp)
		}
	}
}
