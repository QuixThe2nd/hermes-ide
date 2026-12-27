package progresscard

import (
	"errors"
	"slices"
	"strings"
	"unicode/utf8"
)

// boxCost is the fence around a bubble's lines: "```\n" + "\n```".
const boxCost = 8

// Split partitions lines into bubbles whose boxed text fits limit characters.
// A gap that lands on a bubble boundary disappears: the boundary already
// separates the batches. A single line longer than limit gets its own bubble;
// slicing such rows is the caller's job.
func Split(lines []string, limit int) [][]string {
	var groups [][]string
	var current []string
	for _, line := range lines {
		candidate := append(slices.Clone(current), line)
		if len(current) > 0 && boxedLen(candidate) > limit {
			groups = append(groups, trimGap(current))
			candidate = []string{line}
		}
		if len(candidate) == 1 && line == Gap {
			candidate = nil
		}
		current = candidate
	}
	if len(current) > 0 {
		groups = append(groups, trimGap(current))
	}
	return groups
}

func boxedLen(lines []string) int {
	return boxCost + utf8.RuneCountInString(strings.Join(lines, "\n"))
}

func trimGap(lines []string) []string {
	if lines[len(lines)-1] == Gap {
		return lines[:len(lines)-1]
	}
	return lines
}

// Card is a turn's progress output: the bubbles already on the platform and the
// buffer behind the one that can still be edited.
type Card struct {
	Buffer
	Bubbles [][]string
	Writes  int // sends and edits so far; platforms rate-limit both

	limit int
	open  bool // the last bubble is ours to edit
}

// NewCard returns a card whose bubbles hold at most limit characters each.
func NewCard(limit int) *Card {
	return &Card{limit: limit}
}

// Deliver writes the buffer to the platform: into the open bubble, continuing
// in new ones when it no longer fits. Only the last bubble stays editable, so
// the buffer keeps just that bubble's rows. A flush is a Deliver, not a close:
// the live line stays.
func (c *Card) Deliver() {
	groups := Split(c.Lines(), c.limit)
	if len(groups) == 0 {
		return
	}
	c.Writes += len(groups)
	for _, group := range groups {
		if c.open {
			c.Bubbles[len(c.Bubbles)-1] = group
			c.open = false
		} else {
			c.Bubbles = append(c.Bubbles, group)
		}
	}
	c.open = true
	if len(groups) > 1 {
		c.Rows = slices.Clone(groups[len(groups)-1])
		if c.Live != "" {
			c.Rows = c.Rows[:len(c.Rows)-1]
		}
	}
}

// RenameLive puts line, naming the model that really served call, in place of
// call's live line, and reports whether it did. It is the text of an existing
// line and nothing else: once rows, a newer call or a close took the live line
// away the correction is dropped, and so is a name so long that showing it
// would open another bubble. Repeat counting and the batch gap are untouched.
func (c *Card) RenameLive(line string, call int) bool {
	if c.Live == "" || c.Live == line || call == 0 || c.call != call {
		return false
	}
	renamed := append(slices.Clone(c.Rows), line)
	if len(Split(renamed, c.limit)) > len(Split(c.Lines(), c.limit)) {
		return false
	}
	c.Live = line
	return true
}

// Close ends the bubble because other output lands below it. The write that
// happens on close anyway drops the live line. With no rows there is nothing to
// write: a delivered bubble holding only the live line is left as it is (never
// an empty box, never a delete) and an undelivered live line is never sent.
func (c *Card) Close() {
	c.DropLive()
	if len(c.Rows) > 0 {
		c.Deliver()
	}
	c.Buffer, c.open = Buffer{}, false
}

// Cancel is the end-of-turn drain: a last edit of the open bubble without the
// live line. It never opens a bubble for undelivered rows.
func (c *Card) Cancel() {
	c.DropLive()
	if c.open && len(c.Rows) > 0 {
		c.Deliver()
	}
}

// CheckBubble reports the first way lines break the card contract. isLive
// recognises the live line's text.
func CheckBubble(lines []string, isLive func(string) bool) error {
	if len(lines) == 0 {
		return errors.New("empty bubble")
	}
	if lines[0] == Gap || lines[len(lines)-1] == Gap {
		return errors.New("blank line at the edge of a bubble")
	}
	for i, line := range lines[:len(lines)-1] {
		if isLive(line) {
			return errors.New("live line is not the last line")
		}
		if line != Gap {
			continue
		}
		if lines[i+1] == Gap {
			return errors.New("doubled blank line")
		}
		if isLive(lines[i+1]) {
			return errors.New("blank line before the live line")
		}
	}
	return nil
}
