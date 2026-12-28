package main

import (
	"bytes"
	"encoding/json"
	"strings"
	"testing"

	"github.com/QuixThe2nd/hermes-ide/internal/jevnotices"
)

func TestRunFrictionWithoutCredentialFailsClosed(t *testing.T) {
	input := `{"op":"detect_friction","message":"the deploy failed","final_response":"I edited the unit file by hand."}`
	var stdout, stderr bytes.Buffer
	if code := run(strings.NewReader(input), &stdout, &stderr); code != 0 {
		t.Fatalf("exit = %d, stderr = %q", code, stderr.String())
	}
	var result jevnotices.FrictionResult
	if err := json.Unmarshal(stdout.Bytes(), &result); err != nil {
		t.Fatalf("stdout is not a friction result: %q: %v", stdout.String(), err)
	}
	if result.Friction || result.Error != "missing_credential" {
		t.Fatalf("result = %+v", result)
	}
}

func TestRunFrictionValidationFailuresFailClosedOnStdout(t *testing.T) {
	tests := []struct {
		name  string
		input string
		want  string
	}{
		{"empty message", `{"op":"detect_friction","final_response":"done","credential":"k"}`, "empty_message"},
		{"empty response", `{"op":"detect_friction","message":"hi","credential":"k"}`, "empty_response"},
		{"missing credential", `{"op":"detect_friction","message":"hi","final_response":"done"}`, "missing_credential"},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			var stdout, stderr bytes.Buffer
			if code := run(strings.NewReader(test.input), &stdout, &stderr); code != 0 {
				t.Fatalf("exit = %d, stderr = %q", code, stderr.String())
			}
			if stderr.String() != "" {
				t.Fatalf("stderr = %q, want quiet fail-closed result", stderr.String())
			}
			var result jevnotices.FrictionResult
			if err := json.Unmarshal(stdout.Bytes(), &result); err != nil {
				t.Fatalf("stdout is not a friction result: %q: %v", stdout.String(), err)
			}
			if result.Friction || result.Category != "" || result.Severity != "" || result.Error != test.want {
				t.Fatalf("result = %+v, want error %q", result, test.want)
			}
		})
	}
}

// TestRunFrictionResultIsOneJSONLine pins the stdout contract the gateway
// bridge parses: exactly one newline-terminated JSON object carrying the
// verdict fields, even for the fail-closed path.
func TestRunFrictionResultIsOneJSONLine(t *testing.T) {
	input := `{"op":"detect_friction","message":"fix it","final_response":"done","tool_activity":"tools called (1): terminal"}`
	var stdout, stderr bytes.Buffer
	if code := run(strings.NewReader(input), &stdout, &stderr); code != 0 {
		t.Fatalf("exit = %d, stderr = %q", code, stderr.String())
	}
	out := stdout.String()
	if strings.Count(out, "\n") != 1 || !strings.HasSuffix(out, "\n") {
		t.Fatalf("want exactly one newline-terminated line, got %q", out)
	}
	var fields map[string]any
	if err := json.Unmarshal(stdout.Bytes(), &fields); err != nil {
		t.Fatalf("stdout is not one JSON object: %v", err)
	}
	for _, key := range []string{"friction", "category", "severity", "confidence", "error"} {
		if _, ok := fields[key]; !ok {
			t.Errorf("fail-closed result omits %q: %v", key, fields)
		}
	}
}

func TestRunFrictionRejectsWrongFieldTypes(t *testing.T) {
	inputs := []string{
		`{"op":"detect_friction","message":4}`,
		`{"op":"detect_friction","tool_activity":["terminal"]}`,
	}
	for _, input := range inputs {
		var stdout, stderr bytes.Buffer
		if code := run(strings.NewReader(input), &stdout, &stderr); code != 2 {
			t.Errorf("input %s: exit = %d, want 2", input, code)
		}
		if stdout.String() != "" {
			t.Errorf("input %s: wrote %q to stdout on failure", input, stdout.String())
		}
		if !strings.Contains(stderr.String(), "unreadable friction request") {
			t.Errorf("input %s: stderr %q lacks the diagnostic", input, stderr.String())
		}
	}
}
