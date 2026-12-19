package jevnotices

import (
	"fmt"
	"strings"
	"testing"
)

// TestSummarizeToolActivityTable pins the evidence-string contract the
// friction classifier consumes: names in call order, the failure count, the
// 24-name cap with an overflow count, and the empty-turn empty string. Tool
// payloads never appear — the string carries names and counts only.
func TestSummarizeToolActivityTable(t *testing.T) {
	tests := []struct {
		name  string
		names []string
		heads []string
		want  string
	}{
		{
			"no activity at all",
			nil, nil,
			"",
		},
		{
			"results without failures and no calls",
			nil, []string{`{"success": true}`},
			"",
		},
		{
			"calls in order, no failures",
			[]string{"terminal", "read_file", "terminal"},
			[]string{`{"success": true, "output": "ok"}`},
			"tools called (3): terminal, read_file, terminal; tool results reporting errors: 0",
		},
		{
			"structured failure marker",
			[]string{"terminal"},
			[]string{`{"success": false, "error": "boom"}`},
			"tools called (1): terminal; tool results reporting errors: 1",
		},
		{
			"compact failure marker without space",
			[]string{"terminal"},
			[]string{`{"success":false,"error":"boom"}`},
			"tools called (1): terminal; tool results reporting errors: 1",
		},
		{
			"uppercase failure marker",
			[]string{"terminal"},
			[]string{`{"SUCCESS": FALSE}`},
			"tools called (1): terminal; tool results reporting errors: 1",
		},
		{
			"cross marker prefix",
			[]string{"browser_navigate"},
			[]string{"❌ navigation timed out"},
			"tools called (1): browser_navigate; tool results reporting errors: 1",
		},
		{
			"error prefix",
			[]string{"terminal"},
			[]string{"Error: command not found"},
			"tools called (1): terminal; tool results reporting errors: 1",
		},
		{
			"failure without any call",
			nil,
			[]string{`{"success": false}`},
			"tools called (0): ; tool results reporting errors: 1",
		},
		{
			"mixed results count only failures",
			[]string{"terminal", "read_file"},
			[]string{
				`{"success": false, "error": "boom"}`,
				`{"success": true, "output": "fine"}`,
				`{"success": false, "error": "bang"}`,
			},
			"tools called (2): terminal, read_file; tool results reporting errors: 2",
		},
		{
			"success true is not a failure",
			[]string{"terminal"},
			[]string{`{"success": true}`},
			"tools called (1): terminal; tool results reporting errors: 0",
		},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			got := SummarizeToolActivity(test.names, test.heads)
			if got != test.want {
				t.Fatalf("SummarizeToolActivity(%v, %v) = %q, want %q",
					test.names, test.heads, got, test.want)
			}
		})
	}
}

// TestSummarizeToolActivityCapsNames: past the limit the string lists exactly
// the cap and reports the overflow as a count — never more names.
func TestSummarizeToolActivityCapsNames(t *testing.T) {
	names := make([]string, frictionActivityToolLimit+7)
	for i := range names {
		names[i] = fmt.Sprintf("tool_%02d", i)
	}
	got := SummarizeToolActivity(names, nil)
	if !strings.HasPrefix(got, fmt.Sprintf("tools called (%d): ", len(names))) {
		t.Fatalf("missing total count: %q", got)
	}
	if !strings.HasSuffix(got, ", … (+7 more); tool results reporting errors: 0") {
		t.Fatalf("missing overflow count: %q", got)
	}
	if strings.Contains(got, "tool_24") {
		t.Fatalf("names past the cap leaked: %q", got)
	}
	if !strings.Contains(got, "tool_00") || !strings.Contains(got, "tool_23") {
		t.Fatalf("capped prefix names missing: %q", got)
	}
}

// TestSummarizeToolActivityNeverCarriesPayloads: even when the head contains
// payload text, the evidence string carries only names and counts.
func TestSummarizeToolActivityNeverCarriesPayloads(t *testing.T) {
	head := `{"success": false, "error": "secret token abc123 leaked here"}`
	got := SummarizeToolActivity([]string{"terminal"}, []string{head})
	if strings.Contains(got, "secret") || strings.Contains(got, "abc123") {
		t.Fatalf("payload leaked into evidence: %q", got)
	}
}
