package inboxping

import (
	"encoding/json"
	"os"
	"reflect"
	"testing"
)

// The shared contract table (testdata/cases.json) records the decision for
// every branch of the owner-ping contract. The Python contract test
// (tests/plugins/hermes_starts/test_inbox_ping_contract.py) asserts the
// Python twin renders the SAME decisions — through this package's running
// cmd/inboxping binary — so a drift in either twin fails both suites.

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

// decideFromTable re-decodes a table input into Input, so the test exercises
// exactly the wire shape the cmd binary and the Python twin consume.
func decideFromTable(t *testing.T, input map[string]any) Decision {
	t.Helper()
	raw, err := json.Marshal(input)
	if err != nil {
		t.Fatalf("re-encode table input: %v", err)
	}
	var in Input
	if err := json.Unmarshal(raw, &in); err != nil {
		t.Fatalf("decode table input: %v", err)
	}
	return Decide(in)
}

// expectFromTable re-decodes a table expectation into Decision, so the
// comparison is against the recorded wire bytes, not a hand-built struct.
func expectFromTable(t *testing.T, expect map[string]any) Decision {
	t.Helper()
	raw, err := json.Marshal(expect)
	if err != nil {
		t.Fatalf("re-encode table expectation: %v", err)
	}
	var want Decision
	if err := json.Unmarshal(raw, &want); err != nil {
		t.Fatalf("decode table expectation: %v", err)
	}
	return want
}

func TestDecideMatchesSharedTable(t *testing.T) {
	for _, c := range loadSharedCases(t) {
		got := decideFromTable(t, c.Input)
		want := expectFromTable(t, c.Expect)
		if got.Targets == nil {
			got.Targets = []string{}
		}
		if want.Targets == nil {
			want.Targets = []string{}
		}
		if !reflect.DeepEqual(got, want) {
			t.Errorf("%s:\n got: %+v\nwant: %+v", c.Name, got, want)
		}
	}
}

// TestSharedTableCoversTheOwnerContract pins the relationship between the
// table and the contract: every branch that makes the owner ping mandatory
// must have a recorded case, so neither twin can quietly lose one.
func TestSharedTableCoversTheOwnerContract(t *testing.T) {
	names := map[string]bool{}
	for _, c := range loadSharedCases(t) {
		names[c.Name] = true
	}
	required := []string{
		"live_owner_no_extra",
		"live_owner_with_extra_target",
		"extra_equal_to_owner_deduped",
		"extra_non_numeric_ignored",
		"team_owned_app_pings_team_owner_not_pseudo_user",
		"team_owner_invalid_uses_persisted_never_pseudo_user",
		"lookup_failed_uses_persisted_owner_with_warning",
		"lookup_failed_nothing_persisted_refuses",
		"lookup_ok_without_owner_nothing_persisted_refuses",
		"persisted_non_numeric_cannot_save_a_failed_lookup",
	}
	for _, name := range required {
		if !names[name] {
			t.Errorf("shared table lost the %s case", name)
		}
	}
}

func TestDecideNeverRefusesWithALiveOwner(t *testing.T) {
	got := Decide(Input{
		LookupOK:    true,
		Application: map[string]any{"owner": map[string]any{"id": "111111111111111111"}},
	})
	if !got.OK || got.Owner != "111111111111111111" || got.OwnerSource != "live" {
		t.Fatalf("live owner must decide ok with source live, got %+v", got)
	}
	if got.Prefix != "<@111111111111111111>\n" {
		t.Fatalf("single-target prefix must be mention + newline, got %q", got.Prefix)
	}
}

func TestSnowflakeValidation(t *testing.T) {
	valid := []string{"111111111111111111", "  222222222222222222\n", "0"}
	for _, s := range valid {
		if Snowflake(s) == "" {
			t.Errorf("valid snowflake %q rejected", s)
		}
	}
	invalid := []string{"", "   ", "abc", "12 34", "12.34", "-12", "１２３"}
	for _, s := range invalid {
		if Snowflake(s) != "" {
			t.Errorf("invalid snowflake %q accepted as %q", s, Snowflake(s))
		}
	}
}
