package progresscard

import (
	"strings"
	"unicode/utf8"
)

const (
	// HeaderLimit is the longest text, in characters, that may head a batch. The
	// prompt asks for 3-12 words, which fit with room to spare. Longer text is
	// usually a finding and stays a message of its own.
	HeaderLimit = 120

	// headerMinRows is how many rows make a batch. One row already says it all.
	headerMinRows = 2
)

// lineBreaks are the characters Python's str.splitlines breaks a line at.
const lineBreaks = "\n\r\v\f\x1c\x1d\x1e\u0085\u2028\u2029"

// Surface is where a response's tool rows are drawn.
type Surface struct {
	Mode     string // display.tool_progress
	Grouping string // display.tool_progress_grouping
	Editable bool   // the card can still be edited, and stays after the turn
}

// Response is one model response that carries tool calls.
type Response struct {
	Text     string // visible text next to the calls
	Streamed bool   // the user has already seen Text
	RowCalls int    // calls that draw a row; suppressed ones do not count
}

// Header returns the line that heads the batch r opens on s. Without one the
// text is delivered the way it is without a card, as its own message.
//
// Text with a code fence is never a header: a fenced row leaves the box, which
// would tear the header off its rows.
func (s Surface) Header(r Response) (string, bool) {
	text := strings.TrimSpace(r.Text)
	switch {
	case s.Mode != "describe", s.Grouping == "separate", !s.Editable,
		r.Streamed, r.RowCalls < headerMinRows,
		text == "", utf8.RuneCountInString(text) > HeaderLimit,
		strings.ContainsAny(text, lineBreaks),
		strings.Contains(text, "```"), strings.Contains(text, "~~~"):
		return "", false
	}
	return text, true
}
