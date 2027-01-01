package progresscard

import (
	"strings"
	"unicode"
)

// DescribeRetain formats the hindsight_retain row before any platform cap.
// Only the model's display summary is public. Never infer one from the fact,
// context or tags. testdata/retain.json also drives the agent.display renderer.
func DescribeRetain(args map[string]any) string {
	const label = "Saving to long-term memory"
	summary, _ := args["description"].(string)
	var row strings.Builder
	for word := range strings.FieldsFuncSeq(summary, describeSpace) {
		if row.Len() == 0 {
			row.Grow(len(label) + 2 + len(summary))
			row.WriteString(label + ":")
		}
		row.WriteByte(' ')
		row.WriteString(word)
	}
	if row.Len() == 0 {
		return label
	}
	return row.String()
}

// Python's describe cap also treats ASCII information separators as whitespace.
func describeSpace(r rune) bool {
	return unicode.IsSpace(r) || ('\x1c' <= r && r <= '\x1f')
}
