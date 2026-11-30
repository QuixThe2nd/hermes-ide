package inboxping

import (
	"encoding/json"
	"os"
	"reflect"
	"strings"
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

// TestFailureReasonFallbacks pins how the decision narrates a failed lookup:
// a named error is carried through; an unnamed one degrades to "unknown
// error" rather than rendering an empty parenthetical in the refusal.
func TestFailureReasonFallbacks(t *testing.T) {
	named := Decide(Input{LookupOK: false, LookupError: "HTTP 401"})
	if !strings.Contains(named.Refusal, "HTTP 401") {
		t.Errorf("refusal lost the lookup error: %q", named.Refusal)
	}
	unnamed := Decide(Input{LookupOK: false})
	if !strings.Contains(unnamed.Refusal, "unknown error") {
		t.Errorf("refusal for an unnamed failure must say so: %q", unnamed.Refusal)
	}
	// A lookup that succeeded but carried no owner says that instead of
	// blaming the transport.
	empty := Decide(Input{LookupOK: true, Application: map[string]any{}})
	if strings.Contains(empty.Refusal, "unknown error") {
		t.Errorf("successful lookup must not blame the transport: %q", empty.Refusal)
	}
}

// TestDecideMalformedApplicationShapes pins how Decide treats an application
// payload whose owner/team fields arrived in the wrong JSON shape: a wrong
// type is "no owner" (never coerced, never a panic), so with nothing
// persisted the decision is a refusal, and only a valid persisted owner can
// save it. The refusal wording is pinned verbatim — the Python twin renders
// the same bytes.
func TestDecideMalformedApplicationShapes(t *testing.T) {
	refusal := "could not determine the bot owner's Discord user id " +
		"(the application response carried no usable owner); " +
		"refusing to post the start without the owner ping"
	tests := []struct {
		name string
		in   Input
		want Decision
	}{
		{
			name: "owner_string_nothing_persisted_refuses",
			in: Input{
				LookupOK:    true,
				Application: map[string]any{"owner": "111"},
			},
			want: Decision{Targets: []string{}, Refusal: refusal},
		},
		{
			name: "owner_string_uses_persisted",
			in: Input{
				LookupOK:       true,
				Application:    map[string]any{"owner": "111"},
				PersistedOwner: "222222222222222222",
			},
			want: Decision{
				OK:          true,
				Owner:       "222222222222222222",
				OwnerSource: "persisted",
				Targets:     []string{"222222222222222222"},
				Prefix:      "<@222222222222222222>\n",
				Warning: "bot owner lookup failed (the application response " +
					"carried no usable owner); using the persisted owner " +
					"222222222222222222",
			},
		},
		{
			// A numeric id decodes as float64; only string ids are owners.
			name: "owner_id_number_refuses",
			in: Input{
				LookupOK:    true,
				Application: map[string]any{"owner": map[string]any{"id": float64(111111111111111111)}},
			},
			want: Decision{Targets: []string{}, Refusal: refusal},
		},
		{
			name: "owner_id_null_refuses",
			in: Input{
				LookupOK:    true,
				Application: map[string]any{"owner": map[string]any{"id": nil}},
			},
			want: Decision{Targets: []string{}, Refusal: refusal},
		},
		{
			// A team key that is not an object still owns the verdict: the
			// pseudo-user fallback is never reachable.
			name: "team_list_refuses",
			in: Input{
				LookupOK: true,
				Application: map[string]any{
					"owner": map[string]any{"id": "999999999999999999"},
					"team":  []any{"x"},
				},
			},
			want: Decision{Targets: []string{}, Refusal: refusal},
		},
		{
			name: "team_string_refuses",
			in: Input{
				LookupOK: true,
				Application: map[string]any{
					"owner": map[string]any{"id": "999999999999999999"},
					"team":  "not-an-object",
				},
			},
			want: Decision{Targets: []string{}, Refusal: refusal},
		},
		{
			name: "team_owner_user_id_number_refuses",
			in: Input{
				LookupOK: true,
				Application: map[string]any{
					"team": map[string]any{"owner_user_id": float64(333333333333333333)},
				},
			},
			want: Decision{Targets: []string{}, Refusal: refusal},
		},
		{
			// Control row, mirroring the shared table's
			// team_owned_app_pings_team_owner_not_pseudo_user record.
			name: "team_object_wins_over_owner",
			in: Input{
				LookupOK: true,
				Application: map[string]any{
					"owner": map[string]any{"id": "999999999999999999"},
					"team":  map[string]any{"id": "100000000000000002", "owner_user_id": "333333333333333333"},
				},
			},
			want: Decision{
				OK:          true,
				Owner:       "333333333333333333",
				OwnerSource: "live",
				Targets:     []string{"333333333333333333"},
				Prefix:      "<@333333333333333333>\n",
			},
		},
		{
			name: "empty_application_refuses",
			in: Input{
				LookupOK:    true,
				Application: map[string]any{},
			},
			want: Decision{Targets: []string{}, Refusal: refusal},
		},
	}
	for _, tc := range tests {
		got := Decide(tc.in)
		if !reflect.DeepEqual(got, tc.want) {
			t.Errorf("%s:\n got: %+v\nwant: %+v", tc.name, got, tc.want)
		}
		checkInvariants(t, tc.in, got)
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

// checkInvariants enforces the relationships every decision must satisfy,
// whatever the input: ok decisions ping the owner first with a prefix that
// mentions every target exactly once; refusals carry a reason and nothing
// else. Shared by the property test and the fuzzer.
func checkInvariants(t *testing.T, in Input, got Decision) {
	t.Helper()
	if got.OK {
		if got.Refusal != "" {
			t.Errorf("ok decision carries a refusal: %+v", got)
		}
		if len(got.Targets) == 0 {
			t.Fatalf("ok decision has no targets: %+v", got)
		}
		if got.Targets[0] != got.Owner {
			t.Errorf("owner %q is not the first target: %+v", got.Owner, got)
		}
		if got.OwnerSource != "live" && got.OwnerSource != "persisted" {
			t.Errorf("ok decision with unknown owner source %q", got.OwnerSource)
		}
		if (got.Warning != "") != (got.OwnerSource == "persisted") {
			t.Errorf("warning %q inconsistent with source %q", got.Warning, got.OwnerSource)
		}
		wantPrefix := ""
		seen := map[string]int{}
		for _, target := range got.Targets {
			if Snowflake(target) == "" {
				t.Errorf("non-snowflake target %q in %+v", target, got)
			}
			seen[target]++
			wantPrefix += "<@" + target + "> "
		}
		for target, n := range seen {
			if n != 1 {
				t.Errorf("target %q appears %d times in %+v", target, n, got)
			}
		}
		if got.Prefix != strings.TrimSuffix(wantPrefix, " ")+"\n" {
			t.Errorf("prefix %q is not the joined mentions + newline for %+v", got.Prefix, got)
		}
		return
	}
	if got.Refusal == "" {
		t.Errorf("refusal without a reason: %+v", got)
	}
	if got.Owner != "" || got.OwnerSource != "" || got.Prefix != "" ||
		got.Warning != "" || len(got.Targets) != 0 {
		t.Errorf("refusal leaks decision fields: %+v", got)
	}
}

// candidateValues are the input shapes most likely to break the decision:
// snowflakes with edge whitespace, empty values, and non-digit lookalikes.
var candidateValues = []string{
	"", "   ", "111111111111111111", "222222222222222222", " 333333333333333333 ",
	"0", "abc", "12 34", "-12", "１２３", "999999999999999999999999999",
}

// TestDecideInvariantsHoldsAcrossGeneratedInputs walks combinations of the
// inputs the plugin can actually produce and asserts the contract
// relationships hold for every one — the branches cases.json names are the
// recorded points; this covers the space between them.
func TestDecideInvariantsHoldsAcrossGeneratedInputs(t *testing.T) {
	owners := []map[string]any{
		nil,
		{"owner": map[string]any{"id": "111111111111111111"}},
		{"owner": map[string]any{"id": "not-a-snowflake"}},
		{
			"owner": map[string]any{"id": "444444444444444444"},
			"team":  map[string]any{"id": "t1", "owner_user_id": "555555555555555555"},
		},
		{
			"owner": map[string]any{"id": "444444444444444444"},
			"team":  map[string]any{"id": "t1", "owner_user_id": "oops"},
		},
	}
	for _, lookupOK := range []bool{true, false} {
		for _, app := range owners {
			for _, persisted := range candidateValues {
				for _, extra := range candidateValues {
					in := Input{
						LookupOK:       lookupOK,
						LookupError:    "HTTP 503",
						Application:    app,
						PersistedOwner: persisted,
						ExtraID:        extra,
					}
					checkInvariants(t, in, Decide(in))
				}
			}
		}
	}
}

// FuzzDecide throws arbitrary strings at the decision. Beyond "no panic",
// the fuzzer asserts the same invariants as the property test: a corrupted
// or adversarial persisted owner / extra id must never produce a decision
// that posts without an owner ping.
func FuzzDecide(f *testing.F) {
	for _, c := range loadSharedCases(&testing.T{}) {
		raw, err := json.Marshal(c.Input)
		if err != nil {
			f.Fatalf("seed encode: %v", err)
		}
		var in Input
		if err := json.Unmarshal(raw, &in); err != nil {
			f.Fatalf("seed decode: %v", err)
		}
		f.Add(in.LookupOK, in.LookupError, in.PersistedOwner, in.ExtraID)
	}
	f.Fuzz(func(t *testing.T, lookupOK bool, lookupErr, persisted, extra string) {
		in := Input{
			LookupOK:       lookupOK,
			LookupError:    lookupErr,
			PersistedOwner: persisted,
			ExtraID:        extra,
		}
		if lookupOK {
			in.Application = map[string]any{"owner": map[string]any{"id": persisted}}
		}
		checkInvariants(t, in, Decide(in))
	})
}

// TestDecisionWireShapeIsStable pins the exact JSON field set of a Decision.
// The Python twin's contract test compares decisions for exact equality, so
// an added or renamed Go field silently breaks the twins' agreement only at
// runtime — this fails first.
func TestDecisionWireShapeIsStable(t *testing.T) {
	fields := map[string]bool{
		"ok": true, "owner": true, "owner_source": true, "targets": true,
		"prefix": true, "warning": true, "refusal": true,
	}
	for _, d := range []Decision{
		Decide(Input{LookupOK: true, Application: map[string]any{
			"owner": map[string]any{"id": "111111111111111111"}}}),
		Decide(Input{LookupOK: false, LookupError: "HTTP 503"}),
	} {
		raw, err := json.Marshal(d)
		if err != nil {
			t.Fatalf("marshal decision: %v", err)
		}
		var wire map[string]any
		if err := json.Unmarshal(raw, &wire); err != nil {
			t.Fatalf("re-decode decision: %v", err)
		}
		if len(wire) != len(fields) {
			t.Errorf("decision wire fields changed: %v", wire)
		}
		for name := range fields {
			if _, present := wire[name]; !present {
				t.Errorf("decision wire lost field %q: %v", name, wire)
			}
		}
	}
}
