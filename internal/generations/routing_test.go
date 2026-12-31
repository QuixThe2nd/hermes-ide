package generations

import (
	"slices"
	"testing"
)

// overlapState is a three-generation overlap: "old" and "mid" are draining,
// "new" attached last and takes new work. Each draining generation still
// owns one session, and one session belongs to a generation that detached.
func overlapState() RoutingState {
	return RoutingState{
		Attached: []AttachedGeneration{
			{ID: "old", PID: 100},
			{ID: "mid", PID: 200},
			{ID: "new", PID: 50}, // a wrapped PID: attach order decides, not PID
		},
		Owners: map[string]string{
			"on-old":  "old",
			"on-mid":  "mid",
			"on-gone": "gone",
			"cleared": "",
		},
	}
}

func TestRoute(t *testing.T) {
	cases := []struct {
		name     string
		session  string
		excluded []string
		target   int
		want     string // "" = hold
	}{
		{name: "unowned work goes to the newest attached", session: "fresh", want: "new"},
		{name: "a busy session stays on its draining owner", session: "on-old", want: "old"},
		{name: "a detached owner loses the session to the newest", session: "on-gone", want: "new"},
		{name: "a blank owner counts as unowned", session: "cleared", want: "new"},
		{name: "an owner that refused the event is skipped", session: "on-old",
			excluded: []string{"old"}, want: "new"},
		{name: "a refusing newest falls back to the next newest", session: "fresh",
			excluded: []string{"new"}, want: "mid"},
		{name: "blank exclusions exclude nobody", session: "fresh",
			excluded: []string{""}, want: "new"},
		{name: "an event everybody refused is held", session: "on-mid",
			excluded: []string{"new", "mid", "old"}},
		{name: "a target pid beats owner and newest", session: "on-old", target: 200, want: "mid"},
		{name: "a missing target holds instead of falling back", session: "on-old", target: 999},
		{name: "a target that already refused holds", session: "on-old",
			excluded: []string{"mid"}, target: 200},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			got, ok := Route(overlapState(), tc.session, tc.excluded, tc.target)
			if got != tc.want || ok != (tc.want != "") {
				t.Fatalf("Route = %q, %v; want %q", got, ok, tc.want)
			}
		})
	}
	if got, ok := Route(RoutingState{}, "fresh", nil, 0); ok || got != "" {
		t.Fatalf("Route with nothing attached = %q, %v; want hold", got, ok)
	}
}

// TestRouteAfterReattach: a process that reconnects holds a new generation id
// under its old PID, so a target PID must reach whichever id has not refused.
func TestRouteAfterReattach(t *testing.T) {
	st := RoutingState{Attached: []AttachedGeneration{
		{ID: "first-connection", PID: 100},
		{ID: "second-connection", PID: 100},
	}}
	got, ok := Route(st, "s", []string{"first-connection"}, 100)
	if !ok || got != "second-connection" {
		t.Fatalf("Route = %q, %v; want the second connection", got, ok)
	}
}

// TestRoutingInvariants walks every session, exclusion set and target of the
// overlap: a routed event always lands on an attached generation that has not
// refused it, an untargeted event is held only when nobody is left, and
// HandoffEligible promises exactly the targeted routes Route can deliver.
func TestRoutingInvariants(t *testing.T) {
	st := overlapState()
	for mask := range 1 << len(st.Attached) {
		var excluded []string
		for i, g := range st.Attached {
			if mask&(1<<i) != 0 {
				excluded = append(excluded, g.ID)
			}
		}
		for _, session := range []string{"fresh", "on-old", "on-mid", "on-gone"} {
			for _, target := range []int{0, 50, 100, 200, 999} {
				got, ok := Route(st, session, excluded, target)
				if ok {
					attached := slices.ContainsFunc(st.Attached, func(g AttachedGeneration) bool {
						return g.ID == got && (target == 0 || g.PID == target)
					})
					if !attached || slices.Contains(excluded, got) {
						t.Errorf("Route(%s, %v, %d) = ineligible %q", session, excluded, target, got)
					}
				}
				if target == 0 && ok != (len(excluded) < len(st.Attached)) {
					t.Errorf("Route(%s, %v) ok = %v", session, excluded, ok)
				}
				if want := ok && target > 0; HandoffEligible(st, excluded, target) != want {
					t.Errorf("HandoffEligible(%v, %d) = %v, but Route ok = %v",
						excluded, target, !want, ok)
				}
			}
		}
	}
}

func TestRegisterDecision(t *testing.T) {
	cases := []struct {
		name, session, me string
		want              bool
	}{
		{"an unowned session can be claimed", "fresh", "new", true},
		{"the owner can claim again", "on-old", "old", true},
		{"the newest cannot take a live owner's session", "on-old", "new", false},
		{"a detached owner no longer blocks a claim", "on-gone", "new", true},
		{"a blank owner does not block a claim", "cleared", "mid", true},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := RegisterDecision(overlapState(), tc.session, tc.me); got != tc.want {
				t.Fatalf("RegisterDecision = %v, want %v", got, tc.want)
			}
		})
	}
}
