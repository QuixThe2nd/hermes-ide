package main

import (
	"bytes"
	"encoding/json"
	"strings"
	"testing"

	"github.com/QuixThe2nd/hermes-ide/internal/jevnotices"
)

// Validation failures still exit 0 with one JSON line, because the gateway
// reads the error class from stdout.
func TestRunGoalDeliveryValidationFailuresStopOnStdout(t *testing.T) {
	tests := []struct {
		name  string
		input string
		want  string
	}{
		{"no user messages", `{"op":"evaluate_goal_delivery","final_response":"done","credential":"k"}`, "no_user_messages"},
		{"empty response", `{"op":"evaluate_goal_delivery","user_messages":["hi"],"credential":"k"}`, "empty_response"},
		{"missing credential", `{"op":"evaluate_goal_delivery","user_messages":["hi"],"final_response":"done"}`, "missing_credential"},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			var stdout, stderr bytes.Buffer
			if code := run(strings.NewReader(test.input), &stdout, &stderr); code != 0 || stderr.Len() != 0 {
				t.Fatalf("exit = %d, stderr = %q", code, stderr.String())
			}
			if out := stdout.String(); strings.Count(out, "\n") != 1 || !strings.HasSuffix(out, "\n") {
				t.Fatalf("want exactly one line, got %q", out)
			}
			var got jevnotices.GoalDeliveryResult
			if err := json.Unmarshal(stdout.Bytes(), &got); err != nil {
				t.Fatalf("stdout is not a goal delivery result: %v", err)
			}
			if want := (jevnotices.GoalDeliveryResult{Decision: jevnotices.GoalStop, Error: test.want}); got != want {
				t.Fatalf("got %+v, want %+v", got, want)
			}
		})
	}
}

func TestRunGoalDeliveryRejectsWrongFieldTypes(t *testing.T) {
	for _, input := range []string{
		`{"op":"evaluate_goal_delivery","user_messages":"hi","final_response":"done","credential":"k"}`,
		`{"op":"evaluate_goal_delivery","user_messages":[1],"final_response":"done","credential":"k"}`,
		`{"op":"evaluate_goal_delivery","user_messages":["hi"],"final_response":{},"credential":"k"}`,
		`{"op":"evaluate_goal_delivery","user_messages":["hi"],"final_response":"done","forced_turns":"1","credential":"k"}`,
	} {
		var stdout, stderr bytes.Buffer
		if code := run(strings.NewReader(input), &stdout, &stderr); code != 2 {
			t.Errorf("run(%s) = %d, want 2", input, code)
		}
		if stdout.Len() != 0 || !strings.Contains(stderr.String(), "unreadable goal delivery request") {
			t.Errorf("run(%s): stdout = %q, stderr = %q", input, stdout.String(), stderr.String())
		}
	}
}
