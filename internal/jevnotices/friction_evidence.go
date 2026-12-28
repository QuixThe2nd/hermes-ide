package jevnotices

import (
	"fmt"
	"strings"
)

// frictionActivityToolLimit caps how many tool names the evidence string
// lists; the overflow is reported as a count, never as more names.
const frictionActivityToolLimit = 24

// SummarizeToolActivity assembles the compact tool-activity evidence string
// for the friction classifier from the raw records the gateway collected:
// tool call names in call order and bounded heads of tool results. Tool
// payloads never enter the output — only names and the count of results that
// reported failure — so the classifier never sees command output it could be
// steered by. An empty turn (no calls and no failures) yields "".
func SummarizeToolActivity(names []string, resultHeads []string) string {
	failures := 0
	for _, head := range resultHeads {
		if toolResultFailed(head) {
			failures++
		}
	}
	if len(names) == 0 && failures == 0 {
		return ""
	}
	shown := names
	if len(shown) > frictionActivityToolLimit {
		shown = shown[:frictionActivityToolLimit]
	}
	suffix := ""
	if len(names) > len(shown) {
		suffix = fmt.Sprintf(", … (+%d more)", len(names)-len(shown))
	}
	return fmt.Sprintf(
		"tools called (%d): %s%s; tool results reporting errors: %d",
		len(names), strings.Join(shown, ", "), suffix, failures,
	)
}

// toolResultFailed classifies one bounded tool-result head as a failure using
// the structured marker the tool layer emits, or the plain-text error
// prefixes older tools lead with.
func toolResultFailed(head string) bool {
	lower := strings.ToLower(head)
	return strings.Contains(lower, `"success": false`) ||
		strings.Contains(lower, `"success":false`) ||
		strings.HasPrefix(lower, "❌") ||
		strings.HasPrefix(lower, "error")
}
