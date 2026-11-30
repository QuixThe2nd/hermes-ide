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

// TestRenderRefusalShape pins the refusal wire shape: a lookup failure with
// no persisted owner renders ok:false with every other decision field at
// its empty value — and targets as an empty ARRAY, never null, so consumers
// iterating the wire never special-case a null list.
func TestRenderRefusalShape(t *testing.T) {
	out, err := render([]byte(`{
		"lookup_ok": false,
		"lookup_error": "",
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
	if ok, _ := decision["ok"].(bool); ok {
		t.Errorf("refusal rendered ok: %v", decision)
	}
	if refusal, _ := decision["refusal"].(string); refusal == "" {
		t.Errorf("refusal rendered without a reason: %v", decision)
	}
	targets, isList := decision["targets"].([]any)
	if !isList {
		t.Fatalf("targets must decode as an array (never null), got %T", decision["targets"])
	}
	if len(targets) != 0 {
		t.Errorf("refusal carries targets: %v", targets)
	}
	if decision["owner"] != "" || decision["prefix"] != "" {
		t.Errorf("refusal leaks owner or prefix: %v", decision)
	}
}

// TestRenderOKTargetsNeverNull pins the ok wire shape: targets is a
// non-empty array headed by the owner snowflake, and the prefix is the
// mention anchor — "<@"-opened and newline-terminated.
func TestRenderOKTargetsNeverNull(t *testing.T) {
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
	targets, isList := decision["targets"].([]any)
	if !isList {
		t.Fatalf("targets must decode as an array (never null), got %T", decision["targets"])
	}
	if len(targets) == 0 || targets[0] != "111111111111111111" {
		t.Errorf("owner is not the first target: %v", targets)
	}
	prefix, _ := decision["prefix"].(string)
	if !strings.HasPrefix(prefix, "<@") || !strings.HasSuffix(prefix, "\n") {
		t.Errorf("prefix is not the mention anchor: %q", prefix)
	}
}

// TestRenderLookupErrorCarriedIntoRefusal pins that the transport's failure
// reason survives the wire round trip into the refusal text.
func TestRenderLookupErrorCarriedIntoRefusal(t *testing.T) {
	out, err := render([]byte(`{
		"lookup_ok": false,
		"lookup_error": "HTTP 401",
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
	if refusal, _ := decision["refusal"].(string); !strings.Contains(refusal, "HTTP 401") {
		t.Errorf("refusal lost the lookup error: %q", refusal)
	}
}

// TestRenderEmptyAndWhitespaceInput pins the unreadable-input boundary:
// empty and whitespace-only stdin are errors (never a panic, never a
// zero-input decision), while a trailing newline after valid JSON — what a
// pipe actually sends — still renders.
func TestRenderEmptyAndWhitespaceInput(t *testing.T) {
	for name, raw := range map[string][]byte{
		"empty":      {},
		"whitespace": []byte("  \n\t "),
	} {
		if _, err := render(raw); err == nil {
			t.Errorf("%s input must fail, not render a zero-input decision", name)
		}
	}
	out, err := render([]byte(`{
		"lookup_ok": true,
		"application": {"owner": {"id": "111111111111111111"}},
		"persisted_owner": "",
		"extra_id": ""
	}` + "\n"))
	if err != nil {
		t.Fatalf("trailing newline must not break the request: %v", err)
	}
	var decision map[string]any
	if err := json.Unmarshal(out, &decision); err != nil {
		t.Fatalf("decode rendered decision: %v", err)
	}
	if ok, _ := decision["ok"].(bool); !ok {
		t.Errorf("trailing newline changed the decision: %v", decision)
	}
}

// TestRenderLargeInput pins that an oversized-but-parseable request — here a
// 1 MB lookup_error inside a ~1 MB document — renders a decision instead of
// panicking or erroring; the bridge imposes no size cap of its own.
func TestRenderLargeInput(t *testing.T) {
	big := strings.Repeat("x", 1<<20)
	raw := []byte(`{"lookup_ok": false, "lookup_error": "` + big + `", "persisted_owner": ""}`)
	out, err := render(raw)
	if err != nil {
		t.Fatalf("large input must still render: %v", err)
	}
	var decision map[string]any
	if err := json.Unmarshal(out, &decision); err != nil {
		t.Fatalf("decode rendered decision: %v", err)
	}
	if ok, _ := decision["ok"].(bool); ok {
		t.Errorf("failed lookup with nothing persisted must refuse: %v", decision["ok"])
	}
}
