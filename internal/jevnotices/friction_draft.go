package jevnotices

import (
	"fmt"
	"strings"
	"unicode"
)

// frictionExcerptLimit caps each excerpted field in a papercut draft; longer
// text is cut on a rune boundary and marked with an ellipsis.
const frictionExcerptLimit = 200

// FrictionDraftInput carries everything the papercut draft needs: the turn
// evidence (already bounded by the caller), the validated verdict fields,
// and the originating platform. Severity is part of the verdict contract but
// does not appear in the draft text — the papercuts plugin records it as its
// own field.
type FrictionDraftInput struct {
	Message       string  `json:"message"`
	FinalResponse string  `json:"final_response"`
	ToolActivity  string  `json:"tool_activity,omitempty"`
	Category      string  `json:"category"`
	Severity      string  `json:"severity"`
	Confidence    float64 `json:"confidence"`
	Platform      string  `json:"platform,omitempty"`
}

// FrictionDraft is the assembled papercut the gateway hands to the papercuts
// plugin's log action. Summary is prefixed "[auto]" so a classifier-detected
// candidate is never mistaken for agent-confirmed friction; the plugin's own
// validation, redaction, dedup and turn-limit stay authoritative downstream.
type FrictionDraft struct {
	Summary      string `json:"summary"`
	Observed     string `json:"observed"`
	SuggestedFix string `json:"suggested_fix"`
}

// DraftFrictionPapercut assembles the papercut fields for one detected
// friction candidate. Pure: same input, same draft.
func DraftFrictionPapercut(input FrictionDraftInput) FrictionDraft {
	message := frictionExcerpt(input.Message)
	observed := "User message: " + message + "\nFinal response: " + frictionExcerpt(input.FinalResponse)
	if input.ToolActivity != "" {
		observed += "\nTool activity: " + input.ToolActivity
	}
	if input.Platform != "" {
		observed += "\nPlatform: " + input.Platform
	}
	return FrictionDraft{
		Summary: fmt.Sprintf(
			"[auto] Jev retrospective detected %s friction (%.2f): %s",
			input.Category, input.Confidence, message,
		),
		Observed: observed,
		SuggestedFix: fmt.Sprintf(
			"Review the turn and confirm the %s friction; "+
				"auto-detection flags candidates but cannot propose a concrete fix.",
			input.Category,
		),
	}
}

// frictionExcerpt collapses all whitespace runs to single spaces and bounds
// the result to frictionExcerptLimit runes, marking a cut with an ellipsis.
func frictionExcerpt(text string) string {
	joined := strings.Join(strings.Fields(text), " ")
	runes := []rune(joined)
	if len(runes) <= frictionExcerptLimit {
		return joined
	}
	return strings.TrimRightFunc(string(runes[:frictionExcerptLimit-1]), unicode.IsSpace) + "…"
}
