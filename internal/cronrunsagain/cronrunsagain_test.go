package cronrunsagain

import (
	"encoding/json"
	"os"
	"testing"
)

// The shared contract table (testdata/cases.json) records the decision for
// every branch of the retry-wording contract. The Python contract test
// (tests/cron/test_failure_notice_go_twins.py) asserts the Python twin
// renders the SAME decisions — through this package's running
// cmd/cronrunsagain binary — so a drift in either twin fails both suites.

type sharedCase struct {
	Name   string         `json:"name"`
	Input  map[string]any `json:"input"`
	Expect map[string]any `json:"expect"`
}

func loadSharedCases(t *testing.T) []sharedCase {
	t.Helper()
	raw, err := os.ReadFile("testdata/cases.json")
	if err != nil {
		t.Fatalf("read shared table: %v", err)
	}
	var table struct {
		Cases []sharedCase `json:"cases"`
	}
	if err := json.Unmarshal(raw, &table); err != nil {
		t.Fatalf("parse shared table: %v", err)
	}
	if len(table.Cases) == 0 {
		t.Fatal("shared table is empty")
	}
	return table.Cases
}

// inputFromTable re-decodes a table input into Input, so the test
// exercises exactly the wire shape the cmd binary and the Python twin
// consume.
func inputFromTable(t *testing.T, input map[string]any) Input {
	t.Helper()
	raw, err := json.Marshal(input)
	if err != nil {
		t.Fatalf("re-encode table input: %v", err)
	}
	var in Input
	if err := json.Unmarshal(raw, &in); err != nil {
		t.Fatalf("decode table input: %v", err)
	}
	return in
}

func TestDecideMatchesSharedTable(t *testing.T) {
	for _, c := range loadSharedCases(t) {
		in := inputFromTable(t, c.Input)
		got := Decide(in)
		if want := c.Expect["runs_again"]; got.RunsAgain != want {
			t.Errorf("%s: got runs_again %v, want %v", c.Name, got.RunsAgain, want)
		}
		checkInvariants(t, in, got)
	}
}

// TestSharedTableCoversTheWordingContract pins the relationship between the
// table and the contract: every branch that suppresses the "will run again"
// wording must have a recorded case, so neither twin can quietly lose one.
func TestSharedTableCoversTheWordingContract(t *testing.T) {
	names := map[string]bool{}
	for _, c := range loadSharedCases(t) {
		names[c.Name] = true
	}
	required := []string{
		"one_shot_with_spent_budget_never_runs_again",
		"one_shot_kind_alone_never_runs_again",
		"recurring_infinite_budget_runs_again",
		"recurring_budget_not_yet_spent_runs_again",
		"recurring_budget_spent_never_runs_again",
	}
	for _, name := range required {
		if !names[name] {
			t.Errorf("shared table lost the %s case", name)
		}
	}
}

// checkInvariants enforces the relationships every decision must satisfy,
// whatever the input: a one-shot or a spent finite budget never runs again;
// a recurring shape with budget left always does.
func checkInvariants(t *testing.T, in Input, got Decision) {
	t.Helper()
	spent := in.HasTimes && in.Completed >= in.Times
	want := in.ScheduleKind != "once" && !spent
	if got.RunsAgain != want {
		t.Errorf("runs_again %v inconsistent with input %+v", got.RunsAgain, in)
	}
	if in.ScheduleKind == "once" && got.RunsAgain {
		t.Errorf("one-shot schedule claims a next run: %+v", in)
	}
	if spent && got.RunsAgain {
		t.Errorf("spent finite budget claims a next run: %+v", in)
	}
}

// TestDecideInvariantsHoldAcrossGeneratedInputs walks combinations of the
// job states the scheduler can actually book and asserts the contract
// relationships hold for every one — the table records the branch points;
// this covers the space between them.
func TestDecideInvariantsHoldAcrossGeneratedInputs(t *testing.T) {
	kinds := []string{"", "once", "interval", "cron", "ONCE"}
	for _, kind := range kinds {
		for _, hasTimes := range []bool{true, false} {
			for _, times := range []int{0, 1, 3} {
				for _, completed := range []int{0, 1, 2, 5} {
					in := Input{
						ScheduleKind: kind, HasTimes: hasTimes,
						Times: times, Completed: completed,
					}
					checkInvariants(t, in, Decide(in))
				}
			}
		}
	}
}

// TestDecisionWireShapeIsStable pins the exact JSON field set of a
// Decision. The Python twin's contract test compares decisions for exact
// equality, so an added or renamed Go field silently breaks the twins'
// agreement only at runtime — this fails first.
func TestDecisionWireShapeIsStable(t *testing.T) {
	raw, err := json.Marshal(Decide(Input{ScheduleKind: "cron"}))
	if err != nil {
		t.Fatalf("marshal decision: %v", err)
	}
	var wire map[string]any
	if err := json.Unmarshal(raw, &wire); err != nil {
		t.Fatalf("re-decode decision: %v", err)
	}
	if len(wire) != 1 {
		t.Errorf("decision wire fields changed: %v", wire)
	}
	if _, present := wire["runs_again"]; !present {
		t.Errorf("decision wire lost runs_again: %v", wire)
	}
}
