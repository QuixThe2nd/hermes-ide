package workstart

import (
	"strings"
	"testing"
)

// ---------------------------------------------------------------------------
// IsTruthy — mirrors utils.is_truthy_value(value, default=False)
// ---------------------------------------------------------------------------

func TestIsTruthyStringSpellings(t *testing.T) {
	truthy := []string{"1", "true", "yes", "on", "TRUE", " On ", "Yes", "tRuE"}
	for _, s := range truthy {
		if !IsTruthy(s) {
			t.Errorf("IsTruthy(%q) = false, want true", s)
		}
	}
	falsey := []string{"0", "false", "no", "off", "", "  ", "2", "enabled", "y"}
	for _, s := range falsey {
		if IsTruthy(s) {
			t.Errorf("IsTruthy(%q) = true, want false", s)
		}
	}
}

func TestIsTruthyNonStrings(t *testing.T) {
	cases := []struct {
		name  string
		value any
		want  bool
	}{
		{"nil", nil, false},
		{"true", true, true},
		{"false", false, false},
		{"zero float", float64(0), false},
		{"nonzero float", float64(0.5), true},
		{"zero int", 0, false},
		{"nonzero int", 3, true},
		{"empty list", []any{}, false},
		{"nonempty list", []any{1}, true},
		{"empty map", map[string]any{}, false},
		{"nonempty map", map[string]any{"k": 1}, true},
	}
	for _, tc := range cases {
		if got := IsTruthy(tc.value); got != tc.want {
			t.Errorf("%s: IsTruthy(%v) = %v, want %v", tc.name, tc.value, got, tc.want)
		}
	}
}

// ---------------------------------------------------------------------------
// WorkStartBackground — the strict omitted-argument gate
// ---------------------------------------------------------------------------

func TestWorkStartBackgroundSessionMatrix(t *testing.T) {
	cases := []struct {
		name    string
		session Session
		want    bool
	}{
		{
			name:    "interactive session detaches",
			session: InteractiveSession(),
			want:    true,
		},
		{
			name:    "unavailable context answers capable",
			session: Session{ContextAvailable: false},
			want:    true,
		},
		{
			name: "one-shot single-query chat stays inline",
			session: Session{
				ContextAvailable:       true,
				AsyncDeliverySupported: true,
				SingleQuerySession:     true,
			},
			want: false,
		},
		{
			name: "cron session (no delivery, no origin id) stays inline",
			session: Session{
				ContextAvailable:       true,
				AsyncDeliverySupported: false,
			},
			want: false,
		},
		{
			name: "stateless HTTP with declared history consumer detaches",
			session: Session{
				ContextAvailable:               true,
				AsyncDeliverySupported:         false,
				OriginSessionID:                "sess-1",
				SessionHistoryDeliveryDeclared: true,
			},
			want: true,
		},
		{
			name: "stateless HTTP without declared consumer is default-deny",
			session: Session{
				ContextAvailable:       true,
				AsyncDeliverySupported: false,
				OriginSessionID:        "sess-1",
			},
			want: false,
		},
		{
			name: "no delivery and no origin id stays inline",
			session: Session{
				ContextAvailable:               true,
				AsyncDeliverySupported:         false,
				SessionHistoryDeliveryDeclared: true, // irrelevant without an id
			},
			want: false,
		},
	}
	for _, tc := range cases {
		if got := WorkStartBackground(tc.session); got != tc.want {
			t.Errorf("%s: WorkStartBackground() = %v, want %v", tc.name, got, tc.want)
		}
	}
}

// ---------------------------------------------------------------------------
// DeliverySupported — the wide explicit-argument gate
// ---------------------------------------------------------------------------

func TestDeliverySupportedSessionMatrix(t *testing.T) {
	cases := []struct {
		name       string
		session    Session
		wantOK     bool
		wantReason string
	}{
		{
			name:    "interactive session supported",
			session: InteractiveSession(),
			wantOK:  true,
		},
		{
			name:    "unavailable context supported",
			session: Session{ContextAvailable: false},
			wantOK:  true,
		},
		{
			name: "api_server origin id is a wake channel",
			session: Session{
				ContextAvailable:       true,
				AsyncDeliverySupported: false,
				OriginSessionID:        "sess-9",
			},
			wantOK: true,
		},
		{
			name: "single-query still supported on the wide gate",
			session: Session{
				ContextAvailable:       true,
				AsyncDeliverySupported: true,
				SingleQuerySession:     true,
			},
			wantOK: true,
		},
		{
			name: "cron session refused with the owned reason",
			session: Session{
				ContextAvailable:       true,
				AsyncDeliverySupported: false,
			},
			wantOK:     false,
			wantReason: UnsupportedReason,
		},
	}
	for _, tc := range cases {
		ok, reason := DeliverySupported(tc.session)
		if ok != tc.wantOK || reason != tc.wantReason {
			t.Errorf("%s: DeliverySupported() = (%v, %q), want (%v, %q)",
				tc.name, ok, reason, tc.wantOK, tc.wantReason)
		}
	}
}

func TestUnsupportedReasonSaysNoWorkStarted(t *testing.T) {
	// The refusal is user-facing; it must state that nothing was started and
	// name the foreground action, or a model will retry into the same wall.
	for _, fragment := range []string{"NO WORK WAS STARTED", "foreground"} {
		if !strings.Contains(UnsupportedReason, fragment) {
			t.Errorf("UnsupportedReason missing %q: %q", fragment, UnsupportedReason)
		}
	}
}

// ---------------------------------------------------------------------------
// ResolveInternalBackground — explicit internal values never second-guessed
// ---------------------------------------------------------------------------

func TestResolveInternalBackground(t *testing.T) {
	capable := InteractiveSession()
	finite := Session{ContextAvailable: true, AsyncDeliverySupported: false}

	cases := []struct {
		name        string
		explicit    any
		hasExplicit bool
		session     Session
		want        bool
	}{
		{"explicit true on capable session", true, true, capable, true},
		{"explicit true on finite session (as written)", true, true, finite, true},
		{"explicit false on capable session", false, true, capable, false},
		{"explicit string 'no' on capable session", "no", true, capable, false},
		{"explicit string 'yes' on finite session", "yes", true, finite, true},
		{"omitted on capable session detaches", nil, false, capable, true},
		{"omitted on finite session stays inline", nil, false, finite, false},
		{"nil value behaves as omitted", nil, true, capable, true},
		{"nil value behaves as omitted (finite)", nil, true, finite, false},
	}
	for _, tc := range cases {
		if got := ResolveInternalBackground(tc.explicit, tc.hasExplicit, tc.session); got != tc.want {
			t.Errorf("%s: ResolveInternalBackground() = %v, want %v", tc.name, got, tc.want)
		}
	}
}

// ---------------------------------------------------------------------------
// Owned refusal strings
// ---------------------------------------------------------------------------

func TestCapacityErrorNamesCountAndActions(t *testing.T) {
	msg := CapacityError(3)
	for _, fragment := range []string{
		"capacity reached (3 running)",
		"then retry",
		"delegation.max_concurrent_children",
	} {
		if !strings.Contains(msg, fragment) {
			t.Errorf("CapacityError(3) missing %q: %q", fragment, msg)
		}
	}
}

func TestLaneRejectionErrorActionable(t *testing.T) {
	msg := LaneRejectionError("pool at capacity")
	for _, fragment := range []string{
		"NO WORK WAS STARTED",
		"pool at capacity",
		"retry the lane call",
	} {
		if !strings.Contains(msg, fragment) {
			t.Errorf("LaneRejectionError missing %q: %q", fragment, msg)
		}
	}
	// An empty reason falls back to the pool default rather than a blank.
	def := LaneRejectionError("")
	if !strings.Contains(def, defaultPoolReason) {
		t.Errorf("LaneRejectionError(\"\") missing default reason: %q", def)
	}
}

func TestClaudeRejectionErrorActionable(t *testing.T) {
	msg := ClaudeRejectionError("pool at capacity")
	for _, fragment := range []string{"NO WORK WAS STARTED", "pool at capacity", "then retry"} {
		if !strings.Contains(msg, fragment) {
			t.Errorf("ClaudeRejectionError missing %q: %q", fragment, msg)
		}
	}
	def := ClaudeRejectionError("")
	if !strings.Contains(def, defaultPoolReason) {
		t.Errorf("ClaudeRejectionError(\"\") missing default reason: %q", def)
	}
}

func TestMissionRejectionErrorActionable(t *testing.T) {
	msg := MissionRejectionError("capacity reached (3 running)")
	for _, fragment := range []string{
		"rolled back",
		"nothing is running",
		"capacity reached (3 running)",
		"then retry",
	} {
		if !strings.Contains(msg, fragment) {
			t.Errorf("MissionRejectionError missing %q: %q", fragment, msg)
		}
	}
	def := MissionRejectionError("")
	if !strings.Contains(def, "registration refused") {
		t.Errorf("MissionRejectionError(\"\") missing default reason: %q", def)
	}
}

// ---------------------------------------------------------------------------
// DecideLane — session-keyed inline fallback, rejection without execution
// ---------------------------------------------------------------------------

func TestDecideLane(t *testing.T) {
	capable := InteractiveSession()
	finite := Session{ContextAvailable: true, AsyncDeliverySupported: false}
	dispatched := DispatchResult{Status: "dispatched"}
	rejected := DispatchResult{Status: "rejected", Error: "pool at capacity"}

	cases := []struct {
		name      string
		session   Session
		dispatch  DispatchResult
		wantMode  LaneMode
		wantWork  bool
		wantError string
	}{
		{
			name:     "capable session detaches to an envelope",
			session:  capable,
			dispatch: dispatched,
			wantMode: LaneModeEnvelope,
			wantWork: true,
		},
		{
			name:      "capable session rejection errors without work",
			session:   capable,
			dispatch:  rejected,
			wantMode:  LaneModeError,
			wantWork:  false,
			wantError: LaneRejectionError("pool at capacity"),
		},
		{
			name:     "finite session runs inline regardless of pool",
			session:  finite,
			dispatch: rejected, // never consulted: the pool is not reached
			wantMode: LaneModeInline,
			wantWork: true,
		},
		{
			name:     "finite session runs inline on the happy path too",
			session:  finite,
			dispatch: dispatched,
			wantMode: LaneModeInline,
			wantWork: true,
		},
	}
	for _, tc := range cases {
		got := DecideLane(tc.session, tc.dispatch)
		if got.Mode != tc.wantMode || got.WorkStarted != tc.wantWork || got.Error != tc.wantError {
			t.Errorf("%s: DecideLane() = %+v, want mode=%v work=%v error=%q",
				tc.name, got, tc.wantMode, tc.wantWork, tc.wantError)
		}
	}
}

func TestDecideLaneRejectionNeverFallsBackInline(t *testing.T) {
	// THE regression this package pins: an interactive work-start whose
	// dispatch is rejected must neither block the turn on an inline run nor
	// execute the lane at all.
	outcome := DecideLane(
		InteractiveSession(),
		DispatchResult{Status: "rejected", Error: CapacityError(4)},
	)
	if outcome.Mode == LaneModeInline {
		t.Fatal("rejected interactive dispatch fell back inline")
	}
	if outcome.WorkStarted {
		t.Fatal("rejected dispatch started work (double execution on retry)")
	}
	if !strings.Contains(outcome.Error, "NO WORK WAS STARTED") {
		t.Fatalf("rejection error not actionable: %q", outcome.Error)
	}
}
