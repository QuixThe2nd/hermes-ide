package workstart

// Owned-string tests: the user/model-visible refusal and acceptance strings
// ARE the contract (the Python runtime mirrors them verbatim, pinned by the
// shared table). These tests pin the exact text on the Go side so a drift
// fails even before the cross-implementation replay runs.

import (
	"encoding/json"
	"strings"
	"testing"
)

func TestUnsupportedReasonVerbatim(t *testing.T) {
	const want = "background delivery is not available in this session: " +
		"it cannot receive a detached result after the turn ends (a " +
		"one-shot runner such as `hermes -z`, a cron job, or a stateless " +
		"HTTP endpoint). NO WORK WAS STARTED. Run the task in the " +
		"foreground this turn instead."
	if UnsupportedReason != want {
		t.Errorf("UnsupportedReason drifted:\n got: %q\nwant: %q", UnsupportedReason, want)
	}
}

func TestLaneRejectionErrorVerbatim(t *testing.T) {
	const want = "The background dispatch was rejected and NO WORK WAS " +
		"STARTED: can't start new thread. Fix the reported cause, then " +
		"retry the lane call — do not re-run it in a loop."
	if got := LaneRejectionError("can't start new thread"); got != want {
		t.Errorf("LaneRejectionError drifted:\n got: %q\nwant: %q", got, want)
	}
}

func TestClaudeRejectionErrorVerbatim(t *testing.T) {
	const want = "The background dispatch was rejected and NO WORK WAS " +
		"STARTED: can't start new thread. Fix the reported cause, then retry."
	if got := ClaudeRejectionError("can't start new thread"); got != want {
		t.Errorf("ClaudeRejectionError drifted:\n got: %q\nwant: %q", got, want)
	}
}

func TestMissionRejectionErrorVerbatim(t *testing.T) {
	const want = "The background registration was rejected and the " +
		"mission was rolled back — nothing is running and the chat is " +
		"untouched. Reason: the ledger is locked. Fix the reported " +
		"cause, then retry."
	if got := MissionRejectionError("the ledger is locked"); got != want {
		t.Errorf("MissionRejectionError drifted:\n got: %q\nwant: %q", got, want)
	}
}

func TestLaneAcceptanceNoteVerbatim(t *testing.T) {
	const want = "The lane run is underway in the background. The receipt " +
		"re-enters the conversation as a new message when the run " +
		"finishes. Do not wait or poll — just continue."
	if LaneAcceptanceNote != want {
		t.Errorf("LaneAcceptanceNote drifted:\n got: %q\nwant: %q", LaneAcceptanceNote, want)
	}
}

// TestRejectionStringsNeverAdviseInline pins the rejection contract: an
// interactive refusal must never tell the caller to retry foreground (that
// guidance belongs to the session-derived gate, which already chose detach).
func TestRejectionStringsNeverAdviseInline(t *testing.T) {
	rejections := []string{
		LaneRejectionError("x"),
		ClaudeRejectionError("x"),
		MissionRejectionError("x"),
	}
	for _, msg := range rejections {
		if strings.Contains(msg, "in the foreground") {
			t.Errorf("rejection advises a foreground retry (the old blocking contract): %q", msg)
		}
	}
}

// TestRejectionsNeverBlameRunningDelegations pins the uncapped contract: how
// many delegations run is never a reason to refuse, so no owned text may
// report a full pool, point at a limit to raise, or tell the model to wait
// for other work before it retries.
func TestRejectionsNeverBlameRunningDelegations(t *testing.T) {
	kinds := []FormatKind{FormatLaneRejection, FormatClaudeRejection, FormatMissionRejection}
	for _, reason := range []string{"", "can't start new thread"} {
		for _, kind := range kinds {
			text, err := Format(FormatRequest{Kind: kind, Reason: reason})
			if err != nil {
				t.Fatalf("Format(%q): %v", kind, err)
			}
			for _, banned := range []string{
				"capacity", "pool", "concurrent", "config.yaml", "running delegation", "Wait for",
			} {
				if strings.Contains(text, banned) {
					t.Errorf("Format(%q, reason %q) mentions %q: %q", kind, reason, banned, text)
				}
			}
		}
	}
}

// TestRejectionReasonIsOneSentence: dispatch errors arrive with and without
// a final period, padded, or empty. Each must read as one finished sentence
// before the recovery advice.
func TestRejectionReasonIsOneSentence(t *testing.T) {
	builders := map[string]func(string) string{
		"lane": LaneRejectionError, "claude": ClaudeRejectionError, "mission": MissionRejectionError,
	}
	for name, build := range builders {
		want := build("the disk is full")
		if !strings.Contains(want, ": the disk is full. Fix the reported cause, then retry") {
			t.Errorf("%s: reason is not its own sentence: %q", name, want)
		}
		for _, reason := range []string{"the disk is full.", " the disk is full \n", "the disk is full..."} {
			if got := build(reason); got != want {
				t.Errorf("%s(%q) = %q, want %q", name, reason, got, want)
			}
		}
		blank := build("")
		for _, reason := range []string{" ", ".", "\n"} {
			if got := build(reason); got != blank {
				t.Errorf("%s(%q) = %q, want the no-reason text %q", name, reason, got, blank)
			}
		}
	}
}

// ---------------------------------------------------------------------------
// Exhaustive decision properties
// ---------------------------------------------------------------------------

// allSessions enumerates every reachable Session combination.
func allSessions() []Session {
	var out []Session
	for _, ctx := range []bool{false, true} {
		for _, delivery := range []bool{false, true} {
			for _, single := range []bool{false, true} {
				for _, origin := range []string{"", "sess-1"} {
					for _, declared := range []bool{false, true} {
						out = append(out, Session{
							ContextAvailable:               ctx,
							AsyncDeliverySupported:         delivery,
							SingleQuerySession:             single,
							OriginSessionID:                origin,
							SessionHistoryDeliveryDeclared: declared,
						})
					}
				}
			}
		}
	}
	return out
}

// TestDecideLaneModePartition proves over the FULL session × dispatch matrix:
// inline iff the work-start gate says finite; a detached attempt is an
// envelope iff dispatched, else an error; and work_started is false exactly
// on the error arm.
func TestDecideLaneModePartition(t *testing.T) {
	dispatches := []DispatchResult{
		{Status: "dispatched"},
		{Status: "rejected", Error: "can't start new thread"},
		{Status: "rejected"},
	}
	for _, s := range allSessions() {
		workStart := WorkStartBackground(s)
		for _, d := range dispatches {
			got := DecideLane(s, d)
			switch {
			case !workStart:
				if got.Mode != LaneModeInline || !got.WorkStarted || got.Error != "" {
					t.Errorf("session %+v dispatch %+v: finite session must run inline, got %+v", s, d, got)
				}
			case d.Status == "dispatched":
				if got.Mode != LaneModeEnvelope || !got.WorkStarted || got.Error != "" {
					t.Errorf("session %+v: dispatched must return the envelope, got %+v", s, got)
				}
			default:
				if got.Mode != LaneModeError || got.WorkStarted || got.Error == "" {
					t.Errorf("session %+v dispatch %+v: rejection must error without work, got %+v", s, d, got)
				}
			}
		}
	}
}

// TestWorkStartNeverStricterThanDeliveryGate proves the documented relation
// between the two gates: any session the STRICT gate grants a detach on is
// also supported by the WIDE explicit gate. (The converse is false —
// single-query and api-origin sessions are exactly the gap.)
func TestWorkStartNeverStricterThanDeliveryGate(t *testing.T) {
	for _, s := range allSessions() {
		if WorkStartBackground(s) {
			if ok, reason := DeliverySupported(s); !ok {
				t.Errorf("session %+v: work-start gate detaches but delivery gate refuses (%q)", s, reason)
			}
		}
	}
}

// TestSessionJSONRoundTrip pins the wire shape the cmd/workstart binary and
// the Python replay share: a session must survive a JSON round-trip
// field-for-field, or the two replays would silently read different inputs.
func TestSessionJSONRoundTrip(t *testing.T) {
	original := Session{
		ContextAvailable:               true,
		AsyncDeliverySupported:         false,
		SingleQuerySession:             true,
		OriginSessionID:                "sess-42",
		SessionHistoryDeliveryDeclared: true,
	}
	raw, err := json.Marshal(original)
	if err != nil {
		t.Fatalf("marshal: %v", err)
	}
	for _, key := range []string{
		`"context_available"`, `"async_delivery_supported"`,
		`"single_query_session"`, `"origin_session_id"`,
		`"session_history_delivery_declared"`,
	} {
		if !strings.Contains(string(raw), key) {
			t.Errorf("session JSON missing key %s: %s", key, raw)
		}
	}
	var decoded Session
	if err := json.Unmarshal(raw, &decoded); err != nil {
		t.Fatalf("unmarshal: %v", err)
	}
	if decoded != original {
		t.Errorf("round-trip mismatch: got %+v, want %+v", decoded, original)
	}
}

// TestReplayUnknownKindFailsLoudly: an unrecognized case kind must produce a
// visible error in the transcript, never a silent zero value — a table row
// with a typo'd kind would otherwise "pass" against an empty want.
func TestReplayUnknownKindFailsLoudly(t *testing.T) {
	got := Replay(Case{Name: "typo", Kind: "reslove"})
	if !strings.Contains(got.Error, "unknown case kind") {
		t.Errorf("unknown kind must fail loudly, got %+v", got)
	}
}
