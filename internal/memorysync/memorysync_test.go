package memorysync

import (
	"encoding/json"
	"os"
	"testing"
)

// The shared contract table (testdata/sync_cases.json) is asserted from
// BOTH sides: these tests and the Python contract test
// (tests/agent/test_memory_skill_scaffolding.py) read the same bytes, so
// the Go twin and agent/memory_manager.py cannot drift apart.

type sharedTable struct {
	Marker string     `json:"marker"`
	Cases  []syncCase `json:"cases"`
}

// syncCase is one memory-boundary expectation: cleaned turn content plus
// the classifier verdict it carried, and the exact bytes providers must
// receive as user content.
type syncCase struct {
	Name   string `json:"name"`
	Text   string `json:"text"`
	Kind   string `json:"kind"`
	Expect string `json:"expect"`
}

func loadTable(t *testing.T) sharedTable {
	t.Helper()
	raw, err := os.ReadFile("testdata/sync_cases.json")
	if err != nil {
		t.Fatalf("read shared table: %v", err)
	}
	var table sharedTable
	if err := json.Unmarshal(raw, &table); err != nil {
		t.Fatalf("parse shared table: %v", err)
	}
	return table
}

// TestMarkerMatchesSharedTable pins the marker constant against the shared
// table the Python contract test also reads — the exact bytes the memory
// store receives in place of a goal-loop continuation prompt.
func TestMarkerMatchesSharedTable(t *testing.T) {
	if marker := loadTable(t).Marker; GoalContinuationMarker != marker {
		t.Errorf("GoalContinuationMarker = %q, want %q", GoalContinuationMarker, marker)
	}
}

// TestSyncUserContentMatchesSharedTable drives SyncUserContent through
// every expectation in the shared table: goal verdicts map to the fixed
// marker, all other content passes through byte-for-byte.
func TestSyncUserContentMatchesSharedTable(t *testing.T) {
	for _, tc := range loadTable(t).Cases {
		if got := SyncUserContent(tc.Text, tc.Kind); got != tc.Expect {
			t.Errorf("%s: SyncUserContent(%q, %q) = %q, want %q",
				tc.Name, tc.Text, tc.Kind, got, tc.Expect)
		}
	}
}

// TestNonGoalKindsNeverRewrite pins the byte-stability invariant directly:
// any verdict other than the goal kind — including unknown kinds the
// classifier may never emit — leaves the content untouched.
func TestNonGoalKindsNeverRewrite(t *testing.T) {
	const text = "typed bytes stay typed"
	for _, kind := range []string{"", "skill", "message_id", "unknown"} {
		if got := SyncUserContent(text, kind); got != text {
			t.Errorf("SyncUserContent rewrote kind %q content to %q, want verbatim", kind, got)
		}
	}
}
