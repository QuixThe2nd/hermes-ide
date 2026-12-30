package coldtrim

import (
	"encoding/json"
	"math"
	"os"
	"slices"
	"strings"
	"testing"
)

// testdata/trim_cases.json is asserted from both sides: here and in
// tests/agent/test_cold_cache_trim.py, so the Go contract and the Python runtime cannot drift apart.

type caseTable struct {
	Expiry []struct {
		Name      string   `json:"name"`
		TTL       string   `json:"ttl"`
		Automatic any      `json:"automatic"`
		Idle      *float64 `json:"idle"`
		Expect    bool     `json:"expect"`
	} `json:"expiry"`
	Failures []struct {
		Name   string `json:"name"`
		Text   string `json:"text"`
		Expect bool   `json:"expect"`
	} `json:"failures"`
	Selection []struct {
		Name      string     `json:"name"`
		Rows      []tableRow `json:"rows"`
		Padding   int        `json:"padding"`
		Protected []string   `json:"protected"`
		Expect    []int      `json:"expect"`
	} `json:"selection"`
	Savings []struct {
		Name   string `json:"name"`
		Saved  int    `json:"saved"`
		Expect bool   `json:"expect"`
	} `json:"savings"`
	Notes []struct {
		Name      string `json:"name"`
		Tool      string `json:"tool"`
		Skill     string `json:"skill"`
		Chars     int    `json:"chars"`
		SessionID string `json:"session_id"`
		MessageID int64  `json:"message_id"`
		Expect    string `json:"expect"`
	} `json:"notes"`
}

// tableRow builds its text as Head, then Fill filler characters, then Tail.
type tableRow struct {
	Role  string `json:"role"`
	Tool  string `json:"tool"`
	Skill string `json:"skill"`
	Head  string `json:"head"`
	Fill  int    `json:"fill"`
	Tail  string `json:"tail"`
}

func loadTable(t *testing.T) caseTable {
	t.Helper()
	raw, err := os.ReadFile("testdata/trim_cases.json")
	if err != nil {
		t.Fatalf("read shared table: %v", err)
	}
	var table caseTable
	if err := json.Unmarshal(raw, &table); err != nil {
		t.Fatalf("parse shared table: %v", err)
	}
	return table
}

func TestCacheExpired(t *testing.T) {
	for _, tc := range loadTable(t).Expiry {
		if got := CacheExpired(CacheLifetime(tc.TTL, tc.Automatic), tc.Idle); got != tc.Expect {
			t.Errorf("%s: CacheExpired = %v, want %v", tc.Name, got, tc.Expect)
		}
	}
}

// JSON has no literal for these, so the shared table cannot carry them.
func TestCacheLifetimeRejectsNonFiniteNumbers(t *testing.T) {
	for _, configured := range []float64{math.NaN(), math.Inf(1), math.Inf(-1)} {
		if got := CacheLifetime("", configured); got != 3600 {
			t.Errorf("CacheLifetime(%v) = %v, want 3600", configured, got)
		}
	}
}

func TestReportsFailure(t *testing.T) {
	for _, tc := range loadTable(t).Failures {
		if got := ReportsFailure(tc.Text); got != tc.Expect {
			t.Errorf("%s: ReportsFailure(%q) = %v, want %v", tc.Name, tc.Text, got, tc.Expect)
		}
	}
}

func TestSelect(t *testing.T) {
	for _, tc := range loadTable(t).Selection {
		var rows []Row
		for _, row := range tc.Rows {
			rows = append(rows, Row{
				Role: row.Role, Tool: row.Tool, Skill: row.Skill,
				Text: row.Head + strings.Repeat("x", row.Fill) + row.Tail,
			})
		}
		for range tc.Padding {
			rows = append(rows, Row{Role: "user", Text: "ok"})
		}
		protected := make(map[string]bool, len(tc.Protected))
		for _, name := range tc.Protected {
			protected[name] = true
		}
		if got := Select(rows, protected); !slices.Equal(got, tc.Expect) {
			t.Errorf("%s: Select = %v, want %v", tc.Name, got, tc.Expect)
		}
	}
}

func TestWorthCommitting(t *testing.T) {
	for _, tc := range loadTable(t).Savings {
		if got := WorthCommitting(tc.Saved); got != tc.Expect {
			t.Errorf("%s: WorthCommitting(%d) = %v, want %v", tc.Name, tc.Saved, got, tc.Expect)
		}
	}
}

func TestNote(t *testing.T) {
	for _, tc := range loadTable(t).Notes {
		if got := Note(tc.Tool, tc.Skill, tc.Chars, tc.SessionID, tc.MessageID); got != tc.Expect {
			t.Errorf("%s: Note =\n%q, want\n%q", tc.Name, got, tc.Expect)
		}
	}
}

// A note must never qualify for a second trim, or a later cold resume would replace the pointer to
// the original with a pointer to the note.
func TestNoteIsNeverTrimmedAgain(t *testing.T) {
	note := Note("skill_view", strings.Repeat("s", 64), 1<<40, strings.Repeat("d", 64), 1<<62)
	rows := []Row{{Role: "tool", Tool: "skill_view", Text: note}}
	for range KeepNewestMessages {
		rows = append(rows, Row{Role: "user", Text: "ok"})
	}
	if got := Select(rows, nil); len(got) != 0 {
		t.Errorf("Select picked a note: %v", got)
	}
}
