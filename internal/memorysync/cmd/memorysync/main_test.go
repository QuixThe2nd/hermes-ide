package main

import (
	"bytes"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// Golden tests over the SAME shared table the Python contract test replays
// (tests/agent/test_memory_skill_scaffolding.py). The Python side executes
// this binary only when a Go toolchain exists; these tests keep the CLI
// wiring pinned in the Go lane unconditionally.

func tableCases(t *testing.T) []map[string]any {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join("..", "..", "testdata", "sync_cases.json"))
	if err != nil {
		t.Fatalf("read shared table: %v", err)
	}
	var table map[string]any
	if err := json.Unmarshal(raw, &table); err != nil {
		t.Fatalf("parse shared table: %v", err)
	}
	rawCases, ok := table["cases"].([]any)
	if !ok {
		t.Fatal("shared table has no cases array")
	}
	cases := make([]map[string]any, 0, len(rawCases))
	for _, c := range rawCases {
		cases = append(cases, c.(map[string]any))
	}
	return cases
}

func TestSharedTableReplaysMatchEmbeddedExpectations(t *testing.T) {
	for _, tc := range tableCases(t) {
		request, err := json.Marshal(map[string]any{
			"op": "sync_user_content", "text": tc["text"], "kind": tc["kind"],
		})
		if err != nil {
			t.Fatalf("%s: marshal request: %v", tc["name"], err)
		}
		var stdout bytes.Buffer
		if err := run(bytes.NewReader(request), &stdout); err != nil {
			t.Fatalf("%s: run: %v", tc["name"], err)
		}
		var result map[string]any
		if err := json.Unmarshal(stdout.Bytes(), &result); err != nil {
			t.Fatalf("%s: decode result: %v", tc["name"], err)
		}
		if result["user_content"] != tc["expect"] {
			t.Errorf("%s: user_content = %q, want %q", tc["name"], result["user_content"], tc["expect"])
		}
	}
}

func TestRunRejectsUnknownOps(t *testing.T) {
	var stdout bytes.Buffer
	if err := run(strings.NewReader(`{"op": "definitely_not_an_op"}`), &stdout); err == nil {
		t.Fatal("unknown op must fail")
	}
}

func TestRunRejectsJunkJSON(t *testing.T) {
	var stdout bytes.Buffer
	if err := run(strings.NewReader(`{not json`), &stdout); err == nil {
		t.Fatal("malformed JSON must fail")
	}
}
