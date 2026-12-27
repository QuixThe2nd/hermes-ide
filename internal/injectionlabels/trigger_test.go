package injectionlabels

import (
	"encoding/json"
	"math/rand/v2"
	"os"
	"reflect"
	"strings"
	"testing"
	"unicode"
	"unicode/utf8"
)

// triggerEventCase is one events→trigger expectation; triggerRowCase is one
// trigger→row expectation. A row case's secrets are what the injected
// redactor scrubs to "***".
type triggerEventCase struct {
	Name   string           `json:"name"`
	Events []map[string]any `json:"events"`
	Expect TurnTrigger      `json:"expect"`
}

type triggerRowCase struct {
	Name    string      `json:"name"`
	Trigger TurnTrigger `json:"trigger"`
	Secrets []string    `json:"secrets"`
	Expect  string      `json:"expect"`
}

func loadTriggerCases(t *testing.T) (events []triggerEventCase, rows []triggerRowCase) {
	t.Helper()
	raw, err := os.ReadFile("testdata/labels.json")
	if err != nil {
		t.Fatal(err)
	}
	var table struct {
		Events []triggerEventCase `json:"turn_trigger_event_cases"`
		Rows   []triggerRowCase   `json:"turn_trigger_row_cases"`
	}
	if err := json.Unmarshal(raw, &table); err != nil {
		t.Fatal(err)
	}
	if len(table.Events) == 0 || len(table.Rows) == 0 {
		t.Fatal("shared table has no trigger cases")
	}
	return table.Events, table.Rows
}

func scrub(secrets ...string) func(string) string {
	return func(text string) string {
		for _, secret := range secrets {
			text = strings.ReplaceAll(text, secret, "***")
		}
		return text
	}
}

func TestTurnTriggerFromEvents(t *testing.T) {
	cases, _ := loadTriggerCases(t)
	for _, tc := range cases {
		t.Run(tc.Name, func(t *testing.T) {
			if got := NewTurnTrigger(tc.Events); !reflect.DeepEqual(got, tc.Expect) {
				t.Errorf("NewTurnTrigger = %s, want %s", asJSON(t, got), asJSON(t, tc.Expect))
			}
		})
	}
}

func TestTurnTriggerRow(t *testing.T) {
	_, cases := loadTriggerCases(t)
	for _, tc := range cases {
		t.Run(tc.Name, func(t *testing.T) {
			if got := tc.Trigger.Row(scrub(tc.Secrets...)); got != tc.Expect {
				t.Errorf("Row = %q, want %q", got, tc.Expect)
			}
		})
	}
}

// TestTurnTriggerSurvivesAQueue pins that a trigger stored with a queued
// event and read back after a restart renders the same row.
func TestTurnTriggerSurvivesAQueue(t *testing.T) {
	events, _ := loadTriggerCases(t)
	for _, tc := range events {
		trigger := NewTurnTrigger(tc.Events)
		var restored TurnTrigger
		if err := json.Unmarshal([]byte(asJSON(t, trigger)), &restored); err != nil {
			t.Fatalf("%s: %v", tc.Name, err)
		}
		if got, want := restored.Row(scrub()), trigger.Row(scrub()); got != want {
			t.Errorf("%s: row after a round trip = %q, want %q", tc.Name, got, want)
		}
	}
}

// TestEveryKnownKindHasItsOwnRow guards the point of the feature: a trigger
// the producers can name must not read like the generic fallback, and two
// different causes must not read alike.
func TestEveryKnownKindHasItsOwnRow(t *testing.T) {
	generic := TurnTrigger{Kind: TriggerUnknown}.Row(scrub())
	seen := map[string]string{generic: TriggerUnknown}
	check := func(kind string) {
		row := TurnTrigger{Kind: kind, Outcomes: []string{OutcomeFinished}}.Row(scrub())
		if other, dup := seen[row]; dup {
			t.Errorf("kinds %q and %q share the row %q", kind, other, row)
		}
		seen[row] = kind
	}
	for kind := range triggerLines {
		check(kind)
	}
	for kind := range triggerNouns {
		check(kind)
	}
}

// TestRowNeverLeaksPrivateFields delivers events whose private fields all
// hold a marker and proves none of them can reach the row.
func TestRowNeverLeaksPrivateFields(t *testing.T) {
	const marker = "PRIVATE"
	for _, kind := range []string{
		TriggerDelegation, TriggerCommand, "watch_match", "watch_disabled",
		"watch_overflow_tripped", "watch_overflow_released", "solar_flare",
	} {
		for _, notice := range []bool{false, true} {
			event := map[string]any{
				"type": kind, "task_failure_notice": notice, "is_batch": true,
				"goal": "2 parallel subagents: " + marker, "goals": []any{"a", "b"},
				"status": "completed", "exit_code": 0.0,
				"results": []any{map[string]any{"status": "error", "error": marker, "summary": marker}},
			}
			for _, field := range []string{
				"command", "output", "message", "summary", "error", "context", "session_id",
				"session_key", "delegation_id", "pattern", "log_path", "model", "mission_id",
			} {
				event[field] = marker
			}
			if row := NewTurnTrigger([]map[string]any{event}).Row(scrub()); strings.Contains(row, marker) {
				t.Errorf("%s (notice %v) leaks a private field: %q", kind, notice, row)
			}
		}
	}
}

// TestRowIsAlwaysOneSafeLine feeds random hostile descriptions through the
// whole path. Whatever the words are, the row stays one short printable line
// that cannot close the card's code block, ping anyone, or show the secret.
func TestRowIsAlwaysOneSafeLine(t *testing.T) {
	const secret = "hunter2"
	pieces := []string{
		"word", " ", "\n", "\r\n", "\t", "\x00", "\x1b[31m", "\u0085", "\u00a0", "\u200b", "\u202e", "\ufeff",
		"\u2028", "`", "```", "@", "@everyone", "<@1>", "<#2>", "<!here>", "<", "é", "🙂", "e\u0301",
		secret, "hun\u200bter2", "password: ", strings.Repeat("x", 90),
	}
	rng := rand.New(rand.NewPCG(1, 2))
	longest := utf8.RuneCountInString(
		TriggerRowPrefix+"background command failed (exit code 2): ") + triggerDetailLimit
	for range 5000 {
		var text strings.Builder
		for range rng.IntN(12) {
			text.WriteString(pieces[rng.IntN(len(pieces))])
		}
		row := NewTurnTrigger([]map[string]any{{
			"type": TriggerCommand, "exit_code": 2.0, "description": text.String(),
		}}).Row(scrub(secret))
		switch {
		case !strings.HasPrefix(row, TriggerRowPrefix+"background command failed (exit code 2)"):
			t.Fatalf("%q lost the reason: %q", text.String(), row)
		case strings.ContainsFunc(row, unicode.IsControl), strings.ContainsAny(row, "\u2028\u202e\ufeff"):
			t.Fatalf("%q is not one printable line: %q", text.String(), row)
		case strings.Contains(row, "`"), strings.Contains(row, "@everyone"), strings.Contains(row, "<@1"),
			strings.Contains(row, "<#"), strings.Contains(row, "<!"):
			t.Fatalf("%q is still live markup: %q", text.String(), row)
		case strings.Contains(strings.ReplaceAll(row, "\u200b", ""), secret):
			t.Fatalf("%q shows the secret: %q", text.String(), row)
		case utf8.RuneCountInString(row) > longest:
			t.Fatalf("%q is too long: %q", text.String(), row)
		case strings.TrimSpace(row) != row:
			t.Fatalf("%q ends in a space: %q", text.String(), row)
		}
	}
}

// TestGroupCountsEveryUnitOnce delivers random groups of batches and commands
// and checks the count in the row against the units that really ended.
func TestGroupCountsEveryUnitOnce(t *testing.T) {
	statuses := []string{"completed", "error", "interrupted", "unknown"}
	rng := rand.New(rand.NewPCG(3, 4))
	for range 500 {
		var events []map[string]any
		units, failed := 0, 0
		for batch := range 1 + rng.IntN(4) {
			var results []any
			for range 1 + rng.IntN(4) {
				status := statuses[rng.IntN(len(statuses))]
				results = append(results, map[string]any{"status": status})
				units++
				if status == "error" {
					failed++
				}
			}
			id := string(rune('a' + batch))
			// An early notice for a task of this same batch must not add one.
			events = append(events,
				map[string]any{
					"type": TriggerDelegation, "delegation_id": id, "task_failure_notice": true,
					"results": []any{map[string]any{"status": "error"}},
				},
				map[string]any{
					"type": TriggerDelegation, "delegation_id": id, "status": "completed",
					"is_batch": true, "results": results,
				})
		}
		trigger := NewTurnTrigger(events)
		got := map[string]int{}
		for _, outcome := range trigger.Outcomes {
			got[outcome]++
		}
		if len(trigger.Outcomes) != units || got[OutcomeFailed] != failed {
			t.Fatalf("outcomes = %v, want %d units with %d failed", trigger.Outcomes, units, failed)
		}
	}
}

func asJSON(t *testing.T, v any) string {
	t.Helper()
	raw, err := json.Marshal(v)
	if err != nil {
		t.Fatal(err)
	}
	return string(raw)
}
