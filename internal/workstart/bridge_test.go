package workstart

import (
	"encoding/json"
	"strings"
	"testing"
)

func TestDecideMirrorsSharedTableResolvers(t *testing.T) {
	requests := []DecideRequest{
		{Session: Session{ContextAvailable: false}},
		{Session: Session{ContextAvailable: true}},
		{Session: Session{ContextAvailable: true, AsyncDeliverySupported: true}},
		{Session: Session{ContextAvailable: true, SingleQuerySession: true}},
		{Session: Session{
			ContextAvailable:               true,
			OriginSessionID:                "ui-1",
			SessionHistoryDeliveryDeclared: false,
		}},
		{Session: Session{
			ContextAvailable:               true,
			AsyncDeliverySupported:         true,
			OriginSessionID:                "ui-1",
			SessionHistoryDeliveryDeclared: true,
		}},
		{Session: Session{ContextAvailable: true, AsyncDeliverySupported: true},
			Explicit: true, HasExplicit: true},
		{Session: Session{ContextAvailable: true, AsyncDeliverySupported: true},
			Explicit: false, HasExplicit: true},
		{Session: Session{ContextAvailable: true},
			Explicit: "yes", HasExplicit: true},
	}
	for _, req := range requests {
		got := Decide(req)
		wantBackground := ResolveInternalBackground(req.Explicit, req.HasExplicit, req.Session)
		wantSupported, wantReason := DeliverySupported(req.Session)
		if got.Background != wantBackground {
			t.Errorf("Decide(%+v).Background = %v, want %v", req, got.Background, wantBackground)
		}
		if got.DeliverySupported != wantSupported || got.UnsupportedReason != wantReason {
			t.Errorf("Decide(%+v) gate = (%v, %q), want (%v, %q)",
				req, got.DeliverySupported, got.UnsupportedReason, wantSupported, wantReason)
		}
	}
}

func TestDecideLaneOutcomeAttachesAcceptanceNote(t *testing.T) {
	session := Session{ContextAvailable: true, AsyncDeliverySupported: true}

	reply := DecideLaneOutcome(LaneRequest{Session: session, Dispatch: DispatchResult{Status: "dispatched"}})
	if reply.Mode != LaneModeEnvelope {
		t.Fatalf("dispatched outcome mode = %q, want %q", reply.Mode, LaneModeEnvelope)
	}
	if reply.Note != LaneAcceptanceNote {
		t.Fatalf("envelope reply must carry the acceptance note, got %q", reply.Note)
	}

	reply = DecideLaneOutcome(LaneRequest{
		Session:  session,
		Dispatch: DispatchResult{Status: "rejected", Error: "pool at capacity"},
	})
	if reply.Mode != LaneModeError {
		t.Fatalf("rejected outcome mode = %q, want %q", reply.Mode, LaneModeError)
	}
	if reply.Note != "" {
		t.Fatalf("rejected reply must not carry an acceptance note, got %q", reply.Note)
	}
	if !strings.Contains(reply.Error, "NO WORK WAS STARTED") {
		t.Fatalf("rejected reply error not actionable: %q", reply.Error)
	}
}

func TestFormatCoversEveryOwnedString(t *testing.T) {
	reason := "pool at capacity"
	wants := map[FormatKind]string{
		FormatCapacityError:         CapacityError(3),
		FormatBatchCapacityError:    BatchCapacityError(3),
		FormatLaneRejection:         LaneRejectionError(reason),
		FormatClaudeRejection:       ClaudeRejectionError(reason),
		FormatMissionRejection:      MissionRejectionError(reason),
		FormatAcceptanceNote:        LaneAcceptanceNote,
		FormatClaudeAcceptanceNote:  ClaudeAcceptanceNote,
		FormatMissionAcceptanceNote: MissionAcceptanceNote,
	}
	for kind, want := range wants {
		got, err := Format(FormatRequest{Kind: kind, Running: 3, Reason: reason})
		if err != nil {
			t.Fatalf("Format(%q): %v", kind, err)
		}
		if got != want {
			t.Errorf("Format(%q) = %q, want %q", kind, got, want)
		}
	}
	if _, err := Format(FormatRequest{Kind: "nonsense"}); err == nil {
		t.Fatal("unknown format kind must error, not silently produce a string")
	}
}

// TestBridgeSurfaceConsistentWithReplayAcrossSharedTable replays every
// shared-table case through the production bridge surface (Decide /
// DecideLaneOutcome / Format) and requires the same observable outcome the
// twin's Replay produces. The bridge surface is what Python actually calls;
// if it ever drifted from Replay, the Python table replay would keep passing
// against a twin nothing uses while production decided differently.
func TestBridgeSurfaceConsistentWithReplayAcrossSharedTable(t *testing.T) {
	for _, c := range loadSharedCases(t) {
		session := InteractiveSession()
		if c.Session != nil {
			session = *c.Session
		}
		t.Run(c.Name, func(t *testing.T) {
			switch c.Kind {
			case "resolve", "work_start":
				got := Decide(DecideRequest{
					Session:     session,
					Explicit:    c.Explicit,
					HasExplicit: c.HasExplicit,
				})
				if got.Background != *Replay(c).Background {
					t.Errorf("Decide.Background = %v, Replay = %v",
						got.Background, *Replay(c).Background)
				}
			case "delivery_gate":
				got := Decide(DecideRequest{Session: session})
				want := Replay(c)
				if got.DeliverySupported != *want.Supported || got.UnsupportedReason != want.Reason {
					t.Errorf("Decide gate = (%v, %q), Replay = (%v, %q)",
						got.DeliverySupported, got.UnsupportedReason,
						*want.Supported, want.Reason)
				}
			case "lane_outcome":
				got := DecideLaneOutcome(LaneRequest{Session: session, Dispatch: c.Dispatch})
				want := Replay(c)
				if string(got.Mode) != want.Mode || got.WorkStarted != *want.WorkStarted || got.Error != want.Error {
					t.Errorf("DecideLaneOutcome = (%q, %v, %q), Replay = (%q, %v, %q)",
						got.Mode, got.WorkStarted, got.Error,
						want.Mode, *want.WorkStarted, want.Error)
				}
			case "capacity_message":
				assertFormatMatchesReplay(t, c, FormatRequest{Kind: FormatCapacityError, Running: c.Running})
			case "claude_rejection":
				assertFormatMatchesReplay(t, c, FormatRequest{Kind: FormatClaudeRejection, Reason: c.Reason})
			case "mission_rejection":
				assertFormatMatchesReplay(t, c, FormatRequest{Kind: FormatMissionRejection, Reason: c.Reason})
			default:
				t.Fatalf("unknown case kind: %q", c.Kind)
			}
		})
	}
}

func assertFormatMatchesReplay(t *testing.T, c Case, req FormatRequest) {
	t.Helper()
	got, err := Format(req)
	if err != nil {
		t.Fatalf("Format(%q): %v", req.Kind, err)
	}
	if want := Replay(c).Error; got != want {
		t.Errorf("Format(%q) = %q, Replay = %q", req.Kind, got, want)
	}
}

// TestDecideExplicitCoercionSpellings pins the truthy spellings the Python
// bridge depends on: the explicit value arrives JSON-decoded, and Go's
// IsTruthy must agree with Python's is_truthy_value on every spelling the
// internal callers use — a disagreement means the two runtimes resolve the
// same args dict to opposite delivery modes.
func TestDecideExplicitCoercionSpellings(t *testing.T) {
	session := Session{ContextAvailable: true, AsyncDeliverySupported: true}
	for _, raw := range []string{
		`true`, `1`, `"yes"`, `"true"`, `"on"`, `"1"`, `"YES"`, `"On"`,
	} {
		var explicit interface{}
		if err := json.Unmarshal([]byte(raw), &explicit); err != nil {
			t.Fatalf("unmarshal %s: %v", raw, err)
		}
		got := Decide(DecideRequest{Session: session, Explicit: explicit, HasExplicit: true})
		if !got.Background {
			t.Errorf("explicit %s must coerce truthy, got background=false", raw)
		}
	}
	for _, raw := range []string{
		`false`, `0`, `"no"`, `"false"`, `"off"`, `"0"`, `""`, `"NO"`,
	} {
		var explicit interface{}
		if err := json.Unmarshal([]byte(raw), &explicit); err != nil {
			t.Fatalf("unmarshal %s: %v", raw, err)
		}
		got := Decide(DecideRequest{Session: session, Explicit: explicit, HasExplicit: true})
		if got.Background {
			t.Errorf("explicit %s must coerce falsey, got background=true", raw)
		}
	}
}

// TestFormatEmptyReasonDefaultsToPoolReason pins the rejection default: a
// rejection carrying no reason still produces an actionable refusal that
// names the pool rather than a blank.
func TestFormatEmptyReasonDefaultsToPoolReason(t *testing.T) {
	for _, kind := range []FormatKind{
		FormatLaneRejection, FormatClaudeRejection,
	} {
		got, err := Format(FormatRequest{Kind: kind})
		if err != nil {
			t.Fatalf("Format(%q): %v", kind, err)
		}
		if !strings.Contains(got, "pool is at capacity") {
			t.Errorf("Format(%q) without reason = %q, want pool-capacity default", kind, got)
		}
	}
	got, err := Format(FormatRequest{Kind: FormatMissionRejection})
	if err != nil {
		t.Fatalf("Format(mission_rejection): %v", err)
	}
	if !strings.Contains(got, "registration refused") {
		t.Errorf("mission rejection without reason = %q, want registration default", got)
	}
}

// TestDecideLaneOutcomeDuplicateIsAnError pins the idempotent re-arm: a
// duplicate dispatch is not an envelope (no second acceptance note, no
// "running" promise) — the lane reports it through the refusal shape.
func TestDecideLaneOutcomeDuplicateIsAnError(t *testing.T) {
	session := Session{ContextAvailable: true, AsyncDeliverySupported: true}
	reply := DecideLaneOutcome(LaneRequest{
		Session:  session,
		Dispatch: DispatchResult{Status: "duplicate"},
	})
	if reply.Mode != LaneModeError || reply.WorkStarted || reply.Note != "" {
		t.Errorf("duplicate outcome = (%q, %v, %q), want an error with no note",
			reply.Mode, reply.WorkStarted, reply.Note)
	}
}

// TestWireContractFieldNames pins the JSON field names of every
// request/response type the Python bridge (tools/workstart_bridge.py)
// serializes. A renamed tag compiles fine on both sides while the bridge
// silently sends facts the engine never reads — every Session field would
// zero-value to an incapable session and decisions would flip with no test
// failing. This is the wire contract; it must not drift.
func TestWireContractFieldNames(t *testing.T) {
	sessionJSON, err := json.Marshal(Session{
		ContextAvailable:               true,
		AsyncDeliverySupported:         true,
		SingleQuerySession:             true,
		OriginSessionID:                "o",
		SessionHistoryDeliveryDeclared: true,
	})
	if err != nil {
		t.Fatalf("marshal session: %v", err)
	}
	var fields map[string]interface{}
	if err := json.Unmarshal(sessionJSON, &fields); err != nil {
		t.Fatalf("unmarshal session: %v", err)
	}
	for _, want := range []string{
		"context_available", "async_delivery_supported", "single_query_session",
		"origin_session_id", "session_history_delivery_declared",
	} {
		if _, ok := fields[want]; !ok {
			t.Errorf("Session wire format lost %q: %s", want, sessionJSON)
		}
	}

	decideJSON, err := json.Marshal(DecideRequest{
		Session: Session{ContextAvailable: true}, Explicit: true, HasExplicit: true,
	})
	if err != nil {
		t.Fatalf("marshal decide request: %v", err)
	}
	for _, want := range []string{`"session"`, `"explicit"`, `"has_explicit"`} {
		if !strings.Contains(string(decideJSON), want) {
			t.Errorf("DecideRequest wire format lost %s: %s", want, decideJSON)
		}
	}

	laneJSON, err := json.Marshal(LaneRequest{
		Session:  Session{ContextAvailable: true},
		Dispatch: DispatchResult{Status: "rejected", Error: "e"},
	})
	if err != nil {
		t.Fatalf("marshal lane request: %v", err)
	}
	for _, want := range []string{`"session"`, `"dispatch"`, `"status"`, `"error"`} {
		if !strings.Contains(string(laneJSON), want) {
			t.Errorf("LaneRequest wire format lost %s: %s", want, laneJSON)
		}
	}

	formatJSON, err := json.Marshal(FormatRequest{Kind: FormatCapacityError, Running: 2, Reason: "r"})
	if err != nil {
		t.Fatalf("marshal format request: %v", err)
	}
	for _, want := range []string{`"kind"`, `"running"`, `"reason"`} {
		if !strings.Contains(string(formatJSON), want) {
			t.Errorf("FormatRequest wire format lost %s: %s", want, formatJSON)
		}
	}
}

// TestDecideResultOmitsReasonWhenSupported pins the omitempty contract the
// bridge reads: a supported session must NOT carry an unsupported_reason
// key, so the Python side's `or ""` default yields the empty string the
// wide gate's (True, "") shape requires.
func TestDecideResultOmitsReasonWhenSupported(t *testing.T) {
	got := Decide(DecideRequest{
		Session: Session{ContextAvailable: true, AsyncDeliverySupported: true},
	})
	if got.UnsupportedReason != "" {
		t.Fatalf("supported session carried a reason: %q", got.UnsupportedReason)
	}
	raw, err := json.Marshal(got)
	if err != nil {
		t.Fatalf("marshal decide result: %v", err)
	}
	if strings.Contains(string(raw), "unsupported_reason") {
		t.Errorf("supported decide result must omit the reason key: %s", raw)
	}
	for _, want := range []string{`"background"`, `"delivery_supported"`} {
		if !strings.Contains(string(raw), want) {
			t.Errorf("decide result wire format lost %s: %s", want, raw)
		}
	}
}

// TestOwnedStringsStayActionable pins the phrasing invariants every owned
// refusal must keep: say that no work was started, name the retry action —
// never a bare error the model cannot act on.
func TestOwnedStringsStayActionable(t *testing.T) {
	refusals := map[string]string{
		"lane_rejection":    LaneRejectionError("x"),
		"claude_rejection":  ClaudeRejectionError("x"),
		"mission_rejection": MissionRejectionError("x"),
		"unsupported":       UnsupportedReason,
	}
	for name, text := range refusals {
		if !strings.Contains(text, "NO WORK WAS STARTED") &&
			!strings.Contains(text, "nothing is running") {
			t.Errorf("%s refusal does not say no work started: %q", name, text)
		}
		if !strings.Contains(text, "retry") && !strings.Contains(text, "foreground") {
			t.Errorf("%s refusal names no recovery action: %q", name, text)
		}
	}
	notes := map[string]string{
		"lane":    LaneAcceptanceNote,
		"claude":  ClaudeAcceptanceNote,
		"mission": MissionAcceptanceNote,
	}
	for name, note := range notes {
		if !strings.Contains(note, "poll") {
			t.Errorf("%s acceptance note must tell the model not to poll: %q", name, note)
		}
		if !strings.Contains(note, "conversation") {
			t.Errorf("%s acceptance note must say where the result lands: %q", name, note)
		}
	}
}
