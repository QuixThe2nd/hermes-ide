package jevnotices

import (
	"strings"
	"testing"
)

func frictionDraftInput() FrictionDraftInput {
	return FrictionDraftInput{
		Message:       "the deploy script failed again",
		FinalResponse: "I worked around it by editing the unit file.",
		ToolActivity:  "tools called (2): terminal, read_file; tool results reporting errors: 1",
		Category:      "tool",
		Severity:      "major",
		Confidence:    0.9,
		Platform:      "discord",
	}
}

// TestDraftFrictionPapercutTable pins the assembled fields: the [auto]
// marker on the summary, the evidence layout in observed, and the
// confirm-don't-fix suggested fix.
func TestDraftFrictionPapercutTable(t *testing.T) {
	tests := []struct {
		name   string
		mutate func(*FrictionDraftInput)
		want   FrictionDraft
	}{
		{
			"full input",
			func(*FrictionDraftInput) {},
			FrictionDraft{
				Summary: "[auto] Jev retrospective detected tool friction (0.90): the deploy script failed again",
				Observed: "User message: the deploy script failed again\n" +
					"Final response: I worked around it by editing the unit file.\n" +
					"Tool activity: tools called (2): terminal, read_file; tool results reporting errors: 1\n" +
					"Platform: discord",
				SuggestedFix: "Review the turn and confirm the tool friction; " +
					"auto-detection flags candidates but cannot propose a concrete fix.",
			},
		},
		{
			"no tool activity omits the line",
			func(in *FrictionDraftInput) { in.ToolActivity = "" },
			FrictionDraft{
				Summary: "[auto] Jev retrospective detected tool friction (0.90): the deploy script failed again",
				Observed: "User message: the deploy script failed again\n" +
					"Final response: I worked around it by editing the unit file.\n" +
					"Platform: discord",
				SuggestedFix: "Review the turn and confirm the tool friction; " +
					"auto-detection flags candidates but cannot propose a concrete fix.",
			},
		},
		{
			"no platform omits the line",
			func(in *FrictionDraftInput) { in.Platform = "" },
			FrictionDraft{
				Summary: "[auto] Jev retrospective detected tool friction (0.90): the deploy script failed again",
				Observed: "User message: the deploy script failed again\n" +
					"Final response: I worked around it by editing the unit file.\n" +
					"Tool activity: tools called (2): terminal, read_file; tool results reporting errors: 1",
				SuggestedFix: "Review the turn and confirm the tool friction; " +
					"auto-detection flags candidates but cannot propose a concrete fix.",
			},
		},
		{
			"whitespace collapses in excerpts",
			func(in *FrictionDraftInput) {
				in.Message = "the   deploy\n\tscript   failed"
			},
			FrictionDraft{
				Summary: "[auto] Jev retrospective detected tool friction (0.90): the deploy script failed",
				Observed: "User message: the deploy script failed\n" +
					"Final response: I worked around it by editing the unit file.\n" +
					"Tool activity: tools called (2): terminal, read_file; tool results reporting errors: 1\n" +
					"Platform: discord",
				SuggestedFix: "Review the turn and confirm the tool friction; " +
					"auto-detection flags candidates but cannot propose a concrete fix.",
			},
		},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			input := frictionDraftInput()
			test.mutate(&input)
			got := DraftFrictionPapercut(input)
			if got != test.want {
				t.Fatalf("DraftFrictionPapercut() = %+v, want %+v", got, test.want)
			}
		})
	}
}

// TestDraftFrictionPapercutAutoMarker: a classifier-detected candidate must
// never be mistaken for agent-confirmed friction — the marker is mandatory.
func TestDraftFrictionPapercutAutoMarker(t *testing.T) {
	for _, category := range []string{"tool", "docs", "workflow", "platform", "missing_capability", "repo"} {
		input := frictionDraftInput()
		input.Category = category
		draft := DraftFrictionPapercut(input)
		if !strings.HasPrefix(draft.Summary, "[auto] ") {
			t.Errorf("category %q: summary %q lost the [auto] marker", category, draft.Summary)
		}
		if !strings.Contains(draft.SuggestedFix, "the "+category+" friction") {
			t.Errorf("category %q: suggested fix %q lost the category", category, draft.SuggestedFix)
		}
	}
}

// TestDraftFrictionPapercutExcerptCaps: overlong fields are cut on a rune
// boundary at the cap and marked with an ellipsis; multibyte text counts
// runes, not bytes.
func TestDraftFrictionPapercutExcerptCaps(t *testing.T) {
	input := frictionDraftInput()
	input.Message = strings.Repeat("m", frictionExcerptLimit+50)
	input.FinalResponse = strings.Repeat("応", frictionExcerptLimit+50)
	draft := DraftFrictionPapercut(input)

	summaryRunes := []rune(draft.Summary)
	if !strings.HasSuffix(draft.Summary, "…") {
		t.Fatalf("truncated summary lacks the ellipsis: %q", draft.Summary)
	}
	if len(summaryRunes) > len([]rune("[auto] Jev retrospective detected tool friction (0.90): "))+frictionExcerptLimit {
		t.Fatalf("summary exceeds the cap: %d runes", len(summaryRunes))
	}
	observedRunes := []rune(draft.Observed)
	if !strings.Contains(draft.Observed, "応…") {
		t.Fatalf("multibyte response was not cut on a rune boundary")
	}
	if len(observedRunes) == 0 {
		t.Fatalf("observed is empty")
	}
}

// TestDraftFrictionPapercutSeverityStaysOutOfText: severity is a plugin
// field, not draft prose — the gateway forwards it beside the draft.
func TestDraftFrictionPapercutSeverityStaysOutOfText(t *testing.T) {
	input := frictionDraftInput()
	input.Severity = "critical" // not a contract severity; must still not leak
	draft := DraftFrictionPapercut(input)
	for _, field := range []string{draft.Summary, draft.Observed, draft.SuggestedFix} {
		if strings.Contains(field, "critical") {
			t.Fatalf("severity leaked into draft text: %q", field)
		}
	}
}
