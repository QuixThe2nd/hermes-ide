package main

import (
	"encoding/json"
	"os"
	"reflect"
	"strings"
	"testing"
)

// The cmd layer maps wire bytes onto the library twin. These tests pin
// that mapping directly (no subprocess): the shared table
// (testdata/cases.json) flows through the same render path the binary runs
// on stdin, so byte parity is proven at both layers.

type sharedCase struct {
	Name   string         `json:"name"`
	Input  map[string]any `json:"input"`
	Expect map[string]any `json:"expect"`
}

func loadSharedCases(t *testing.T) []sharedCase {
	t.Helper()
	raw, err := os.ReadFile("../../testdata/cases.json")
	if err != nil {
		t.Fatalf("read shared table: %v", err)
	}
	var table struct {
		Cases []sharedCase `json:"cases"`
	}
	if err := json.Unmarshal(raw, &table); err != nil {
		t.Fatalf("parse shared table: %v", err)
	}
	return table.Cases
}

// TestRenderMatchesSharedTable drives every table record through render —
// the same function main runs — and compares the re-decoded decision
// against the recorded expectation.
func TestRenderMatchesSharedTable(t *testing.T) {
	for _, c := range loadSharedCases(t) {
		rawInput, err := json.Marshal(c.Input)
		if err != nil {
			t.Fatalf("%s: re-encode input: %v", c.Name, err)
		}
		out, err := render(rawInput)
		if err != nil {
			t.Fatalf("%s: render: %v", c.Name, err)
		}
		var got map[string]any
		if err := json.Unmarshal(out, &got); err != nil {
			t.Fatalf("%s: decode rendered decision: %v", c.Name, err)
		}
		if !reflect.DeepEqual(got, c.Expect) {
			t.Errorf("%s:\n got: %v\nwant: %v", c.Name, got, c.Expect)
		}
	}
}

func TestRenderRejectsUnreadableInput(t *testing.T) {
	for name, raw := range map[string][]byte{
		"empty":      {},
		"whitespace": []byte("  \n\t "),
		"not_json":   []byte("{not-json"),
	} {
		if _, err := render(raw); err == nil {
			t.Errorf("%s input must fail, not render a zero-input decision", name)
		} else if !strings.Contains(err.Error(), "unreadable request") {
			t.Errorf("%s error must name the failure, got %v", name, err)
		}
	}
}

// TestRenderIgnoresUnknownInputFields keeps the wire forwards-compatible:
// the Python twin may send keys the Go build predates (or vice versa), and
// neither side may fail or let them sway the decision.
func TestRenderIgnoresUnknownInputFields(t *testing.T) {
	base := `{
		"for_failure": true, "target_platform": "discord",
		"origin_platform": "discord", "origin_user_id": "111222333444555666"
	}`
	withExtras := `{
		"for_failure": true, "target_platform": "discord",
		"origin_platform": "discord", "origin_user_id": "111222333444555666",
		"future_field": 1, "job": {"id": "ab12cd34"}
	}`
	want, err := render([]byte(base))
	if err != nil {
		t.Fatalf("render base: %v", err)
	}
	got, err := render([]byte(withExtras))
	if err != nil {
		t.Fatalf("render with unknown fields: %v", err)
	}
	if string(got) != string(want) {
		t.Errorf("unknown input fields changed the decision:\nbase:  %s\nextra: %s", want, got)
	}
}

// TestRenderOutputShapeIsFixed pins the wire contract the Python twin is
// compared against: mention_user_id is always present, so consumers
// compare whole decisions rather than presence subsets.
func TestRenderOutputShapeIsFixed(t *testing.T) {
	for name, raw := range map[string]string{
		"ping":    `{"for_failure": true, "target_platform": "discord", "origin_platform": "discord", "origin_user_id": "111222333444555666"}`,
		"no_ping": `{"for_failure": false, "target_platform": "discord", "origin_platform": "discord", "origin_user_id": "111222333444555666"}`,
	} {
		out, err := render([]byte(raw))
		if err != nil {
			t.Fatalf("%s: render: %v", name, err)
		}
		var decision map[string]any
		if err := json.Unmarshal(out, &decision); err != nil {
			t.Fatalf("%s: decode rendered decision: %v", name, err)
		}
		if len(decision) != 1 {
			t.Errorf("%s: rendered decision carries unexpected fields: %v", name, decision)
		}
		if _, present := decision["mention_user_id"]; !present {
			t.Errorf("%s: rendered decision lost mention_user_id: %v", name, decision)
		}
	}
}
