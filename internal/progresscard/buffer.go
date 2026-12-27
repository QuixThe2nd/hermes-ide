// Package progresscard states where lines go on an editable tool-progress card.
//
// A card shows tool rows plus at most one live line, "📤 Sending to <model>",
// which means "a request is out right now". The live line is always last. Rows
// of the response it announced take its place: the spot it held becomes one
// blank line, so each response's rows form a visible batch. A response that
// says in one short line what its calls are for heads its batch with that line.
//
// gateway/progress_live_line.py is the Python twin the gateway pump runs.
// testdata/card_scenarios.json is asserted against this package and against the
// real pump (tests/gateway/test_progress_live_line.py), so they cannot drift.
// Production Python never runs this module.
package progresscard

import (
	"fmt"
	"slices"
)

// Gap is the blank line between the rows of two LLM responses.
const Gap = ""

// Buffer holds the lines of the bubble that can still be edited.
//
// The live line is kept out of Rows, and a gap or a header is only written
// together with the row that follows it. The last entry of Rows is therefore a
// real row, which is what lets a repeat counter rewrite it blindly. The one
// exception is a header whose batch drew no row; headers says which lines are.
type Buffer struct {
	Rows  []string
	Live  string
	call  int // the provider call Live announces, 0 = unknown
	shown int // leading Rows whose present text the platform shows

	// newBatch is set by a live line and consumed by the next row. It outlives
	// Live: dropping the line does not merge two responses into one batch.
	newBatch bool

	header  string // accepted, waiting for the first row of its batch
	headers []int  // indexes of the headers in Rows
}

// PlaceLive shows line as the live line of the given provider call. A retry or
// a second call with no rows in between replaces the previous one and leaves no
// gap behind.
func (b *Buffer) PlaceLive(line string, call int) {
	b.settleHeader()
	b.Live, b.call, b.newBatch = line, call, true
}

// PlaceHeader accepts the header of the batch that follows. It changes nothing
// on the card yet: it is written together with its first row, so it never costs
// a write of its own and the live line stays last until then.
func (b *Buffer) PlaceHeader(line string) {
	b.settleHeader()
	b.header, b.newBatch = line, true
}

// PlaceRow appends a tool row. The first row after a live line takes over the
// live line's position, preceded by a gap unless the bubble starts here, and by
// the header of its batch.
func (b *Buffer) PlaceRow(row string) {
	b.openBatch()
	b.Rows = append(b.Rows, row)
}

func (b *Buffer) openBatch() {
	if b.newBatch && len(b.Rows) > 0 {
		b.Rows = append(b.Rows, Gap)
	}
	if b.header != "" {
		b.headers = append(b.headers, len(b.Rows))
		b.Rows = append(b.Rows, b.header)
	}
	b.Live, b.newBatch, b.header = "", false, ""
}

// settleHeader keeps the text of a header whose batch drew no row, because
// every call was refused before it started: it stays as a line of its own.
func (b *Buffer) settleHeader() {
	if b.header != "" {
		b.openBatch()
	}
}

// CountRepeat renders the count-th repeat of row on the row itself. It is not
// a new row: a live line stays where it is. With no row to count on (the bubble
// was just closed, or a header is last) the counted row is placed instead.
func (b *Buffer) CountRepeat(row string, count int) {
	counted := fmt.Sprintf("%s (×%d)", row, count+1)
	last := len(b.Rows) - 1
	if last < 0 || slices.Contains(b.headers, last) {
		b.PlaceRow(counted)
		return
	}
	b.Rows[last] = counted
	b.shown = min(b.shown, last)
}

// keepLast drops all but the last n rows, which moved to a new bubble.
func (b *Buffer) keepLast(n int) {
	dropped := len(b.Rows) - n
	b.Rows = slices.Clone(b.Rows[dropped:])
	var headers []int
	for _, i := range b.headers {
		if i >= dropped {
			headers = append(headers, i-dropped)
		}
	}
	b.headers = headers
}

// DropLive removes the live line because the bubble is closing.
func (b *Buffer) DropLive() {
	b.Live = ""
}

// Lines is what the bubble shows: the rows, then the live line.
func (b *Buffer) Lines() []string {
	lines := append([]string(nil), b.Rows...)
	if b.Live != "" {
		lines = append(lines, b.Live)
	}
	return lines
}

// Producer is the agent-side memory feeding a card. A provider call clears the
// repeat count, so the same row in two responses stays two plain rows and only
// a repeat inside one response becomes a counter.
type Producer struct {
	last    string
	repeats int
	calls   int
}

// Row records a tool row and returns how often it has repeated (0 = new row).
func (p *Producer) Row(row string) int {
	if row == p.last {
		p.repeats++
	} else {
		p.last, p.repeats = row, 0
	}
	return p.repeats
}

// Call records a provider call and returns its id, which is never reused.
func (p *Producer) Call() int {
	*p = Producer{calls: p.calls + 1}
	return p.calls
}

// Header records a batch header: what follows it is a new row.
func (p *Producer) Header() {
	*p = Producer{calls: p.calls}
}
