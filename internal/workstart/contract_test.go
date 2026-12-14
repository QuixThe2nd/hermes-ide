package workstart

// Shared-table tests: every case in testdata/workstart_cases.json runs
// through Replay (replay.go) and must equal the table's `want`;
// tests/tools/test_workstart_go_contract.py enforces the same table against
// the Python runtime implementation.

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
)

func loadSharedCases(t *testing.T) []Case {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join("testdata", "workstart_cases.json"))
	if err != nil {
		t.Fatalf("read shared table: %v", err)
	}
	var table struct {
		Cases []Case `json:"cases"`
	}
	if err := json.Unmarshal(raw, &table); err != nil {
		t.Fatalf("parse shared table: %v", err)
	}
	if len(table.Cases) == 0 {
		t.Fatal("shared table is empty — the contract is unpinned")
	}
	return table.Cases
}

// TestSharedTableWantParity requires the twin to produce the table's want
// transcript for every case; the Python contract test enforces the same
// table against the runtime implementation.
func TestSharedTableWantParity(t *testing.T) {
	for _, c := range loadSharedCases(t) {
		got, err := json.Marshal(Replay(c))
		if err != nil {
			t.Fatalf("%s: marshal transcript: %v", c.Name, err)
		}
		want, err := json.Marshal(c.Want)
		if err != nil {
			t.Fatalf("%s: marshal want: %v", c.Name, err)
		}
		if string(got) != string(want) {
			t.Errorf("%s: transcript %s, want %s", c.Name, got, want)
		}
	}
}

// TestSharedTableDeterministic runs every shared-table case through the twin
// twice and requires identical transcripts: the policy is a pure function of
// its inputs, so any nondeterminism is a bug in the twin.
func TestSharedTableDeterministic(t *testing.T) {
	for _, c := range loadSharedCases(t) {
		first, err1 := json.Marshal(Replay(c))
		second, err2 := json.Marshal(Replay(c))
		if err1 != nil || err2 != nil {
			t.Fatalf("%s: transcript marshal: %v / %v", c.Name, err1, err2)
		}
		if string(first) != string(second) {
			t.Errorf("%s: nondeterministic transcript: %s vs %s", c.Name, first, second)
		}
	}
}

// TestSharedTableCoversEveryKind guards against a table that silently drops
// a resolver: each case kind must appear at least once.
func TestSharedTableCoversEveryKind(t *testing.T) {
	seen := map[string]int{}
	for _, c := range loadSharedCases(t) {
		seen[c.Kind]++
	}
	for _, kind := range []string{
		"resolve", "work_start", "delivery_gate", "capacity_message",
		"lane_outcome", "claude_rejection", "mission_rejection",
	} {
		if seen[kind] == 0 {
			t.Errorf("shared table has no %q case", kind)
		}
	}
}
