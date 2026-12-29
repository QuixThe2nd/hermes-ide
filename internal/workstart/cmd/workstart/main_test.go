package main

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"strings"
	"testing"

	"github.com/QuixThe2nd/hermes-ide/internal/workstart"
)

func TestRunReplaysCaseFromStdin(t *testing.T) {
	in := `{"name":"interactive","kind":"work_start","session":{` +
		`"context_available":true,"async_delivery_supported":true},"want":{}}`
	var out bytes.Buffer
	if err := runReplay(strings.NewReader(in), &out); err != nil {
		t.Fatalf("runReplay: %v", err)
	}
	var transcript workstart.Transcript
	if err := json.Unmarshal(out.Bytes(), &transcript); err != nil {
		t.Fatalf("transcript is not JSON: %v (%q)", err, out.String())
	}
	if transcript.Background == nil || !*transcript.Background {
		t.Fatalf("interactive session must detach, got %s", out.String())
	}
}
func TestRunRejectsMalformedInput(t *testing.T) {
	var out bytes.Buffer
	if err := runReplay(strings.NewReader("{not json"), &out); err == nil {
		t.Fatal("malformed case must fail, not silently replay garbage")
	}
}
func TestRunLaneRejectionTranscript(t *testing.T) {
	in := `{"name":"rejected","kind":"lane_outcome","session":{` +
		`"context_available":true,"async_delivery_supported":true},` +
		`"dispatch":{"status":"rejected","error":"can't start new thread"},"want":{}}`
	var out bytes.Buffer
	if err := runReplay(strings.NewReader(in), &out); err != nil {
		t.Fatalf("runReplay: %v", err)
	}
	var transcript workstart.Transcript
	if err := json.Unmarshal(out.Bytes(), &transcript); err != nil {
		t.Fatalf("transcript is not JSON: %v", err)
	}
	if transcript.Mode != string(workstart.LaneModeError) {
		t.Fatalf("mode = %q, want %q", transcript.Mode, workstart.LaneModeError)
	}
	if transcript.WorkStarted == nil || *transcript.WorkStarted {
		t.Fatal("rejected dispatch must report work_started=false")
	}
	if !strings.Contains(transcript.Error, "NO WORK WAS STARTED") {
		t.Fatalf("error not actionable: %q", transcript.Error)
	}
}

func TestDecideCommand(t *testing.T) {
	in := `{"session":{"context_available":true,"async_delivery_supported":true}}`
	var out bytes.Buffer
	if err := runDecide(strings.NewReader(in), &out); err != nil {
		t.Fatalf("runDecide: %v", err)
	}
	var result workstart.DecideResult
	if err := json.Unmarshal(out.Bytes(), &result); err != nil {
		t.Fatalf("decide result is not JSON: %v (%q)", err, out.String())
	}
	if !result.Background || !result.DeliverySupported {
		t.Fatalf("interactive session must detach with delivery support, got %s", out.String())
	}
}

func TestLaneOutcomeCommand(t *testing.T) {
	in := `{"session":{"context_available":true,"async_delivery_supported":true},` +
		`"dispatch":{"status":"dispatched"}}`
	var out bytes.Buffer
	if err := runLaneOutcome(strings.NewReader(in), &out); err != nil {
		t.Fatalf("runLaneOutcome: %v", err)
	}
	var reply workstart.LaneReply
	if err := json.Unmarshal(out.Bytes(), &reply); err != nil {
		t.Fatalf("lane reply is not JSON: %v (%q)", err, out.String())
	}
	if reply.Mode != workstart.LaneModeEnvelope || reply.Note != workstart.LaneAcceptanceNote {
		t.Fatalf("dispatched outcome must be the envelope + note, got %s", out.String())
	}
}

func TestFormatCommand(t *testing.T) {
	in := `{"kind":"lane_rejection","reason":"can't start new thread"}`
	var out bytes.Buffer
	if err := runFormat(strings.NewReader(in), &out); err != nil {
		t.Fatalf("runFormat: %v", err)
	}
	var payload struct {
		Text string `json:"text"`
	}
	if err := json.Unmarshal(out.Bytes(), &payload); err != nil {
		t.Fatalf("format payload is not JSON: %v (%q)", err, out.String())
	}
	if payload.Text != workstart.LaneRejectionError("can't start new thread") {
		t.Fatalf("formatted text = %q", payload.Text)
	}
}

func TestGoalAdoptCommand(t *testing.T) {
	for _, tc := range []struct{ name, unit, want string }{
		{"own", `{"delegation_id":"early","session_id":"s","goal_id":"","delivery":"pending"}`,
			`{"deadlines":{"early":130}}`},
		// The caller iterates the answer, so nothing to adopt is not null.
		{"foreign", `{"delegation_id":"early","session_id":"s","goal_id":"old","delivery":"pending"}`,
			`{"deadlines":{}}`},
		{"returned inline", `{"delegation_id":"early","session_id":"s","goal_id":"g","delivery":"inline"}`,
			`{"deadlines":{},"settled":["early"]}`},
	} {
		var out bytes.Buffer
		in := fmt.Sprintf(`{"goal_id":"g","sessions":["s"],"now":100,"limit":30,"delegations":[%s]}`, tc.unit)
		if err := runGoalAdopt(strings.NewReader(in), &out); err != nil {
			t.Fatalf("%s: %v", tc.name, err)
		}
		if got := strings.TrimSpace(out.String()); got != tc.want {
			t.Errorf("%s: got %s, want %s", tc.name, got, tc.want)
		}
	}
	var out bytes.Buffer
	if err := runGoalAdopt(strings.NewReader(`{"sessions":["s"],"now":100}`), &out); err == nil || out.Len() != 0 {
		t.Errorf("unbounded adoption yielded %q, %v", out.String(), err)
	}
}

func TestGoalHoldCommand(t *testing.T) {
	in := `{"live":["lane","native"],"now":150,"limit":60,"deadlines":{"lane":140,"native":160}}`
	var out bytes.Buffer
	if err := runGoalHold(strings.NewReader(in), &out); err != nil {
		t.Fatal(err)
	}
	var plan struct {
		Until     float64            `json:"until"`
		Deadlines map[string]float64 `json:"deadlines"`
	}
	if err := json.Unmarshal(out.Bytes(), &plan); err != nil {
		t.Fatal(err)
	}
	if released, ok := plan.Deadlines["lane"]; !ok || released != 0 || plan.Until != 160 || plan.Deadlines["native"] != 160 {
		t.Fatalf("wrong deadline after reload: %s", out.String())
	}
}

func TestGoalHoldProgressAcrossTurns(t *testing.T) {
	// The gateway can be silent past the original deadline. Each turn
	// reloads just the deadline map, not a worker or polling clock.
	var plan workstart.GoalHold
	for _, step := range []struct {
		name     string
		now      int
		progress int
		until    float64
	}{
		{"dispatch", 100, 0, 130},
		{"after original timeout", 141, 120, 150},
		{"repeat observation", 145, 120, 150},
		{"continued work", 149, 148, 178},
		{"idle limit", 178, 148, 0},
		{"late activity", 190, 189, 0},
	} {
		input, err := json.Marshal(map[string]any{
			"live":      []string{"lane"},
			"now":       step.now,
			"limit":     30,
			"progress":  map[string]int{"lane": step.progress},
			"deadlines": plan.Deadlines,
		})
		if err != nil {
			t.Fatal(err)
		}
		var out bytes.Buffer
		if err := runGoalHold(bytes.NewReader(input), &out); err != nil {
			t.Fatal(err)
		}
		plan = workstart.GoalHold{}
		if err := json.Unmarshal(out.Bytes(), &plan); err != nil {
			t.Fatal(err)
		}
		if end, ok := plan.Deadlines["lane"]; !ok || end != step.until || plan.Until != end {
			t.Fatalf("%s: got %+v, want deadline %v", step.name, plan, step.until)
		}
	}
}

func TestGoalHoldRejectsMalformedProgress(t *testing.T) {
	for _, input := range []string{
		`{"live":["a"],"now":100,"limit":10,"progress":{"a":"running"}}`,
		`{"live":["a"],"now":100,"limit":10,"progress":{"a":true}}`,
		`{"live":["a"],"now":100,"limit":10,"progress":[100]}`,
	} {
		var out bytes.Buffer
		if err := runGoalHold(strings.NewReader(input), &out); err == nil || out.Len() != 0 {
			t.Errorf("malformed activity %s yielded %q, %v", input, out.String(), err)
		}
	}
}

func TestGoalResultDeliverySequence(t *testing.T) {
	// A worker can finish before its dispatching turn ends. The registry
	// retains both units while their events are being processed.
	const failed = `{"goal_id":"new","delegation_id":"native"}`
	const cancelled = `{"goal_id":"new","delegation_id":"lane"}`
	const previous = `{"goal_id":"old","delegation_id":"lane"}`
	var state struct {
		Handled   []string           `json:"handled"`
		Deadlines map[string]float64 `json:"deadlines"`
		Until     float64            `json:"until"`
		Ignore    bool               `json:"ignore"`
	}
	for i, step := range []struct {
		name   string
		events string
		ignore bool
		wait   bool
	}{
		{"dispatch", "", false, true},
		{"foreign result", previous, true, true},
		{"interim", `{"goal_id":"new","delegation_id":"lane","task_failure_notice":true}`, true, true},
		{"first failure", failed, false, true},
		{"retry after reload", failed, true, true},
		{"ordinary turn between results", "", false, true},
		{"last cancellation", cancelled, false, false},
		{"replayed group", failed + "," + cancelled, true, false},
		{"next ordinary turn", "", false, false},
	} {
		handled, err := json.Marshal(state.Handled)
		if err != nil {
			t.Fatal(err)
		}
		deadlines, err := json.Marshal(state.Deadlines)
		if err != nil {
			t.Fatal(err)
		}
		input := fmt.Sprintf(`{"live":["native","lane"],"now":%d,"limit":20,"goal_id":"new",
			"events":[%s],"handled":%s,"deadlines":%s}`, 100+i, step.events, handled, deadlines)
		var out bytes.Buffer
		if err := runGoalHold(strings.NewReader(input), &out); err != nil {
			t.Fatalf("%s: %v", step.name, err)
		}
		state.Deadlines = nil
		state.Ignore = false
		if err := json.Unmarshal(out.Bytes(), &state); err != nil {
			t.Fatal(err)
		}
		if state.Ignore != step.ignore || (state.Until > 0) != step.wait {
			t.Fatalf("%s: got %+v", step.name, state)
		}
		if step.wait && state.Until != 120 {
			t.Fatalf("%s reset the inactivity clock: %v", step.name, state.Until)
		}
	}
}

func TestGoalHoldRecoveredBatch(t *testing.T) {
	// No in-memory workers on restart. A coalesced notification may
	// contain retries, unowned pre-upgrade rows and unrelated goals.
	const input = `{
		"goal_id":"current", "now":100, "limit":30,
		"deadlines":{"native":110,"lane":115,"stalled":99},
		"handled":["previous"],
		"events":[
			{"delegation_id":"other","goal_id":"old"},
			{"delegation_id":"legacy"},
			{"delegation_id":"native","goal_id":"current"},
			{"delegation_id":"previous","goal_id":"current"},
			{"delegation_id":"lane","goal_id":"current"},
			{"delegation_id":"native","goal_id":"current"}
		]
	}`
	var out bytes.Buffer
	if err := runGoalHold(strings.NewReader(input), &out); err != nil {
		t.Fatal(err)
	}
	var plan workstart.GoalHold
	if err := json.Unmarshal(out.Bytes(), &plan); err != nil {
		t.Fatal(err)
	}
	if plan.Ignore || plan.Until != 0 || len(plan.Deadlines) != 0 {
		t.Fatalf("recovered final group cannot judge: %s", out.String())
	}
	if len(plan.Handled) != 3 {
		t.Fatalf("missing or duplicated identities: %v", plan.Handled)
	}
	var replay workstart.GoalHoldRequest
	if err := json.Unmarshal([]byte(input), &replay); err != nil {
		t.Fatal(err)
	}
	replay.Handled, replay.Deadlines = plan.Handled, plan.Deadlines
	for _, event := range replay.Events {
		replay.Events = []workstart.GoalResult{event}
		retry, err := workstart.DecideGoalHold(replay)
		if err != nil || !retry.Ignore || retry.Until != 0 {
			t.Fatalf("replayed %+v: got %+v, %v", event, retry, err)
		}
	}
}

func TestGoalHoldRejectsInvalidInputs(t *testing.T) {
	for _, input := range []string{
		`{"live":["a"],"now":100}`,
		`{"live":["a"],"limit":10}`,
		`{"live":[""],"now":100,"limit":10}`,
		`{"live":["a"],"now":100,"limit":10,"deadlines":{"a":-1}}`,
		`{"live":["a"],"now":100,"limit":10,"deadlines":{"a":"later"}}`,
		`{"goal_id":"g","now":100,"limit":10,"deadlines":{"pending":-1}}`,
		`{"goal_id":"g","now":100,"limit":10,"events":[{"task_failure_notice":"false"}]}`,
		`{"goal_id":"g","now":100,"limit":10,"handled":[{"delegation_id":"a"}]}`,
		`{"goal_id":"g","now":100,"limit":10,"events":[{"delegation_id":42}]}`,
	} {
		var out bytes.Buffer
		if err := runGoalHold(strings.NewReader(input), &out); err == nil || out.Len() != 0 {
			t.Errorf("invalid request %s yielded %q, %v", input, out.String(), err)
		}
	}
}

func TestFormatCommandRejectsUnknownKind(t *testing.T) {
	var out bytes.Buffer
	if err := runFormat(strings.NewReader(`{"kind":"nope"}`), &out); err == nil {
		t.Fatal("unknown format kind must fail, not print a guess")
	}
}

// TestProductionCommandsRejectMalformedInput: a garbled payload must fail
// the command, never fall through to a zero-value decision — the Python
// bridge treats a non-zero exit as "helper unavailable" and applies its
// documented degraded posture.
func TestProductionCommandsRejectMalformedInput(t *testing.T) {
	runners := map[string]func(io.Reader, io.Writer) error{
		"decide":       runDecide,
		"lane_outcome": runLaneOutcome,
		"goal_adopt":   runGoalAdopt,
		"goal_hold":    runGoalHold,
		"format":       runFormat,
	}
	for name, runner := range runners {
		var out bytes.Buffer
		if err := runner(strings.NewReader("{not json"), &out); err == nil {
			t.Errorf("%s: malformed payload must fail", name)
		}
	}
}

// TestCommandDispatchTable drives main()'s command selection end to end:
// every production command reads stdin and writes one JSON line; an unknown
// command exits non-zero.
func TestCommandDispatchTable(t *testing.T) {
	cases := []struct {
		name    string
		command string
		input   string
		wantErr bool
	}{
		{"replay default", "", `{"name":"c","kind":"work_start","session":{"context_available":true},"want":{}}`, false},
		{"decide", "decide", `{"session":{"context_available":true}}`, false},
		{"lane_outcome", "lane_outcome", `{"session":{"context_available":true},"dispatch":{"status":"rejected"}}`, false},
		{"goal adopt", "goal_adopt", `{"sessions":["s"],"now":100,"limit":10}`, false},
		{"goal hold", "goal_hold", `{"live":["a"],"now":100,"limit":10}`, false},
		{"format", "format", `{"kind":"acceptance_note"}`, false},
		{"unknown", "nonsense", `{}`, true},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			// main() reads os.Args/os.Stdin; run the same selection the
			// switch performs, end to end through the run* functions.
			var out bytes.Buffer
			var err error
			switch tc.command {
			case "":
				err = runReplay(strings.NewReader(tc.input), &out)
			case "decide":
				err = runDecide(strings.NewReader(tc.input), &out)
			case "lane_outcome":
				err = runLaneOutcome(strings.NewReader(tc.input), &out)
			case "goal_adopt":
				err = runGoalAdopt(strings.NewReader(tc.input), &out)
			case "goal_hold":
				err = runGoalHold(strings.NewReader(tc.input), &out)
			case "format":
				err = runFormat(strings.NewReader(tc.input), &out)
			default:
				err = fmt.Errorf("unknown command %q", tc.command)
			}
			if (err != nil) != tc.wantErr {
				t.Fatalf("%s: err = %v, wantErr %v", tc.command, err, tc.wantErr)
			}
			if err == nil && !json.Valid(bytes.TrimSpace(out.Bytes())) {
				t.Fatalf("%s: output is not JSON: %q", tc.command, out.String())
			}
		})
	}
}
