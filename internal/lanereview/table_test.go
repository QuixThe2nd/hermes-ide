package lanereview

import (
	"encoding/json"
	"os"
	"testing"
)

// sharedTable is the contract table the Python twin is piped through by
// tests/hermes_cli/test_lanereview_contract.py. A rule change must update
// both implementations and this data at once or the suites disagree.
type sharedTable struct {
	ParseSlot []struct {
		Name string          `json:"name"`
		Raw  json.RawMessage `json:"raw"`
		Want *Slot           `json:"want"`
	} `json:"parse_slot"`
	ParseVerdict []struct {
		Name string `json:"name"`
		Text string `json:"text"`
		Want struct {
			Status string `json:"status"`
			Detail string `json:"detail"`
		} `json:"want"`
	} `json:"parse_verdict"`
}

// loadSharedTable fails when a required section is absent or empty, so a
// later dataless edit cannot make the contract silently pass.
func loadSharedTable(t *testing.T) sharedTable {
	t.Helper()
	raw, err := os.ReadFile("testdata/cases.json")
	if err != nil {
		t.Fatalf("read shared table: %v", err)
	}
	var table sharedTable
	if err := json.Unmarshal(raw, &table); err != nil {
		t.Fatalf("decode shared table: %v", err)
	}
	required := map[string]int{
		"parse_slot":    len(table.ParseSlot),
		"parse_verdict": len(table.ParseVerdict),
	}
	for section, count := range required {
		if count == 0 {
			t.Fatalf("shared table missing required section %q", section)
		}
	}
	return table
}

func TestSharedTableParseSlot(t *testing.T) {
	for _, testCase := range loadSharedTable(t).ParseSlot {
		slot, ok := ParseSlot(testCase.Raw)
		if testCase.Want == nil {
			if ok {
				t.Errorf("%s: expected an invalid slot, got %+v", testCase.Name, slot)
			}
			continue
		}
		if !ok {
			t.Errorf("%s: expected a valid slot, got invalid", testCase.Name)
			continue
		}
		got, want := asJSON(t, slot), asJSON(t, *testCase.Want)
		if got != want {
			t.Errorf("%s: got %s want %s", testCase.Name, got, want)
		}
	}
}

func TestSharedTableParseVerdict(t *testing.T) {
	for _, testCase := range loadSharedTable(t).ParseVerdict {
		status, detail := ParseVerdict(testCase.Text)
		if status != testCase.Want.Status || detail != testCase.Want.Detail {
			t.Errorf("%s: got (%q, %q) want (%q, %q)",
				testCase.Name, status, detail, testCase.Want.Status, testCase.Want.Detail)
		}
	}
}

// asJSON renders a value through encoding/json so comparisons use JSON
// equality (nil versus empty, key order, number formatting).
func asJSON(t *testing.T, value any) string {
	t.Helper()
	encoded, err := json.Marshal(value)
	if err != nil {
		t.Fatalf("marshal for comparison: %v", err)
	}
	return string(encoded)
}
