package main

import (
	"bytes"
	"encoding/json"
	"os"
	"path/filepath"
	"reflect"
	"testing"
)

// The library package's own test answers the shared table through a
// SEPARATE op switch (goAnswer in retrybackoff_test.go). This test drives
// the CLI's answer() against the same table so the executable contract —
// the one the Python suite actually shells out to — cannot drift from the
// library implementation it wraps.
func TestAnswerMatchesSharedTable(t *testing.T) {
	raw, err := os.ReadFile(filepath.Join("..", "..", "testdata", "retrybackoff_cases.json"))
	if err != nil {
		t.Fatalf("read shared table: %v", err)
	}
	var doc struct {
		Cases []map[string]any `json:"cases"`
	}
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.UseNumber()
	if err := dec.Decode(&doc); err != nil {
		t.Fatalf("parse shared table: %v", err)
	}
	if len(doc.Cases) == 0 {
		t.Fatal("shared table holds no cases")
	}
	for _, c := range doc.Cases {
		name, _ := c["name"].(string)
		t.Run(name, func(t *testing.T) {
			got, err := answer(c)
			if err != nil {
				t.Fatalf("answer: %v", err)
			}
			want, ok := c["expect"].(map[string]any)
			if !ok {
				t.Fatalf("case %q has no expect object", name)
			}
			if !reflect.DeepEqual(canonical(got), canonical(want)) {
				t.Fatalf("cli answer ≠ table expect\n got:  %#v\n want: %#v", got, want)
			}
		})
	}
}

// canonical normalizes answers to plain comparable values so numeric
// answers compare by value across representations: json.Number and Go
// ints both become float64 (100 and 100.0 are the same answer), and
// *float64 answer fields (nil = JSON null) become their pointee.
func canonical(v any) any {
	switch t := v.(type) {
	case json.Number:
		f, err := t.Float64()
		if err != nil {
			return t.String()
		}
		return f
	case *float64:
		if t == nil {
			return nil
		}
		return *t
	case int:
		return float64(t)
	case map[string]any:
		out := make(map[string]any, len(t))
		for k, vv := range t {
			out[k] = canonical(vv)
		}
		return out
	case []any:
		out := make([]any, len(t))
		for i, vv := range t {
			out[i] = canonical(vv)
		}
		return out
	default:
		return v
	}
}

// TestAnswerUnknownOpFails pins the CLI's failure contract: an op the twin
// does not implement is an error (exit 2 at the main() boundary), never a
// silently wrong answer.
func TestAnswerUnknownOpFails(t *testing.T) {
	if _, err := answer(map[string]any{"op": "does_not_exist"}); err == nil {
		t.Fatal("unknown op must fail loudly")
	}
}

// TestEveryOpCoveredByTheTable pins that each op the CLI implements is
// exercised by at least one shared-table row — a new op without a table
// row ships untested against the Python twin.
func TestEveryOpCoveredByTheTable(t *testing.T) {
	raw, err := os.ReadFile(filepath.Join("..", "..", "testdata", "retrybackoff_cases.json"))
	if err != nil {
		t.Fatalf("read shared table: %v", err)
	}
	var doc struct {
		Cases []map[string]any `json:"cases"`
	}
	if err := json.Unmarshal(raw, &doc); err != nil {
		t.Fatalf("parse shared table: %v", err)
	}
	covered := map[string]bool{}
	for _, c := range doc.Cases {
		if op, _ := c["op"].(string); op != "" {
			covered[op] = true
		}
	}
	for _, op := range []string{
		"parse_retry_after", "jittered_base", "jitter_bounds", "zai_overload",
		"adaptive_policy", "zai_ceiling", "format_reset_window",
		"reset_delay_from_message", "surface", "rate_limit_wait",
		"rate_limit_classified", "transport_classified", "rate_limit_next",
		"transport_next", "extended_kind", "provider_reset_seconds",
		"rate_limit_status",
	} {
		if !covered[op] {
			t.Errorf("op %q has no shared-table row", op)
		}
	}
}
