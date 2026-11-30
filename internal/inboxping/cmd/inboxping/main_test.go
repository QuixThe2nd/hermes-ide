package main

import (
	"encoding/json"
	"os"
	"reflect"
	"strings"
	"testing"
)

// The cmd layer maps wire bytes onto the library twin. These tests pin that
// mapping directly (no subprocess): the shared table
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
// the same function main runs — and compares the re-decoded decision against
// the recorded expectation.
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
		var got, want map[string]any
		if err := json.Unmarshal(out, &got); err != nil {
			t.Fatalf("%s: decode rendered decision: %v", c.Name, err)
		}
		want = c.Expect
		// JSON re-decoding normalizes the empty targets list to nil on one
		// side only; compare with both sides normalized.
		if got["targets"] == nil {
			got["targets"] = []any{}
		}
		if want["targets"] == nil {
			want["targets"] = []any{}
		}
		if !reflect.DeepEqual(got, want) {
			t.Errorf("%s:\n got: %v\nwant: %v", c.Name, got, want)
		}
	}
}

func TestRenderRejectsUnreadableInput(t *testing.T) {
	if _, err := render([]byte("{not-json")); err == nil {
		t.Fatal("unreadable request must fail, not render an empty-owner decision")
	} else if !strings.Contains(err.Error(), "unreadable request") {
		t.Fatalf("error must name the failure, got %v", err)
	}
}

// TestRenderIgnoresUnknownInputFields keeps the wire forwards-compatible:
// the Python twin may send keys the Go build predates (or vice versa), and
// neither side may fail or let them sway the decision.
func TestRenderIgnoresUnknownInputFields(t *testing.T) {
	base := `{
		"lookup_ok": true,
		"application": {"owner": {"id": "111111111111111111"}},
		"persisted_owner": "",
		"extra_id": ""
	}`
	withExtras := `{
		"lookup_ok": true,
		"application": {"owner": {"id": "111111111111111111"}, "future_field": 1},
		"persisted_owner": "",
		"extra_id": "",
		"future_top_level": {"nested": true},
		"application_v2": null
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
// compared against: every Decision field is always present, so consumers
// compare whole decisions rather than presence subsets.
func TestRenderOutputShapeIsFixed(t *testing.T) {
	out, err := render([]byte(`{
		"lookup_ok": true,
		"application": {"owner": {"id": "111111111111111111"}},
		"persisted_owner": "",
		"extra_id": ""
	}`))
	if err != nil {
		t.Fatalf("render: %v", err)
	}
	var decision map[string]any
	if err := json.Unmarshal(out, &decision); err != nil {
		t.Fatalf("decode rendered decision: %v", err)
	}
	want := map[string]bool{
		"ok": true, "owner": true, "owner_source": true, "targets": true,
		"prefix": true, "warning": true, "refusal": true,
	}
	for key := range want {
		if _, present := decision[key]; !present {
			t.Errorf("rendered decision lost the %q field", key)
		}
	}
	if len(decision) != len(want) {
		t.Errorf("rendered decision carries unexpected fields: %v", decision)
	}
}
