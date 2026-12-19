package cronfailureping

import (
	"encoding/json"
	"os"
	"strings"
	"testing"
)

// The shared contract table (testdata/cases.json) records the decision for
// every branch of the owner-ping contract. The Python contract test
// (tests/cron/test_failure_notice_go_twins.py) asserts the Python twin
// renders the SAME decisions — through this package's running
// cmd/cronfailureping binary — so a drift in either twin fails both suites.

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
		if want := c.Expect["mention_user_id"]; got.MentionUserID != want {
			t.Errorf("%s: got mention_user_id %q, want %q", c.Name, got.MentionUserID, want)
		}
		checkInvariants(t, in, got)
	}
}

// TestSharedTableCoversThePingContract pins the relationship between the
// table and the contract: every branch that gates the ping must have a
// recorded case, so neither twin can quietly lose one.
func TestSharedTableCoversThePingContract(t *testing.T) {
	names := map[string]bool{}
	for _, c := range loadSharedCases(t) {
		names[c.Name] = true
	}
	required := []string{
		"failure_lane_same_platform_mentions_origin_user",
		"success_lane_never_mentions",
		"cross_platform_target_mentions_nobody",
		"missing_origin_user_id_mentions_nobody",
		"non_numeric_id_passes_through_verbatim",
	}
	for _, name := range required {
		if !names[name] {
			t.Errorf("shared table lost the %s case", name)
		}
	}
}

// checkInvariants enforces the relationships every decision must satisfy,
// whatever the input: only the failure lane pings, only on the origin's own
// platform, and the id is the origin's verbatim (trimmed).
func checkInvariants(t *testing.T, in Input, got Decision) {
	t.Helper()
	trimmed := strings.TrimSpace(in.OriginUserID)
	samePlatform := in.TargetPlatform != "" && in.OriginPlatform != "" &&
		strings.EqualFold(in.TargetPlatform, in.OriginPlatform)
	wantPing := in.ForFailure && trimmed != "" && samePlatform
	if (got.MentionUserID != "") != wantPing {
		t.Errorf("mention %q inconsistent with input %+v", got.MentionUserID, in)
	}
	if got.MentionUserID != "" && got.MentionUserID != trimmed {
		t.Errorf("mention %q is not the origin id %q verbatim", got.MentionUserID, trimmed)
	}
	if !in.ForFailure && got.MentionUserID != "" {
		t.Errorf("success lane pings %q — successful deliveries never mention", got.MentionUserID)
	}
	if samePlatform && in.ForFailure && trimmed != "" && got.MentionUserID == "" {
		t.Errorf("failure lane on the origin platform dropped the ping for %+v", in)
	}
}

// TestDecideInvariantsHoldAcrossGeneratedInputs walks combinations of the
// inputs the scheduler can actually produce and asserts the contract
// relationships hold for every one — the table records the branch points;
// this covers the space between them.
func TestDecideInvariantsHoldAcrossGeneratedInputs(t *testing.T) {
	platforms := []string{"", "discord", "Discord", "matrix", "whatsapp"}
	ids := []string{"", "   ", "111222333444555666", "@owner:server.example", " x "}
	for _, forFailure := range []bool{true, false} {
		for _, target := range platforms {
			for _, origin := range platforms {
				for _, uid := range ids {
					in := Input{
						ForFailure:     forFailure,
						TargetPlatform: target,
						OriginPlatform: origin,
						OriginUserID:   uid,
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
	raw, err := json.Marshal(Decide(Input{
		ForFailure: true, TargetPlatform: "discord",
		OriginPlatform: "discord", OriginUserID: "111222333444555666",
	}))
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
	if _, present := wire["mention_user_id"]; !present {
		t.Errorf("decision wire lost mention_user_id: %v", wire)
	}
}
