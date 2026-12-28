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
//
// headers are the indexes of the batch headers in lines. A header is never left
// behind as the last line of a bubble: it moves with the row that no longer
// fits, unless the two together fit no bubble at all.
func Split(lines []string, limit int, headers ...int) [][]string {
	var groups [][]string
	var current []string
	for i, line := range lines {
		candidate := append(slices.Clone(current), line)
		if len(current) > 0 && boxedLen(candidate) > limit {
			candidate = []string{line}
			last := len(current) - 1
			if last > 0 && line != Gap && slices.Contains(headers, i-1) {
				if pair := []string{current[last], line}; boxedLen(pair) <= limit {
					current, candidate = current[:last], pair
				}
			}
			groups = append(groups, trimGap(current))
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

	limit   int
	open    bool // the last bubble is ours to edit
	refused bool // the platform turns every edit down
	frozen  bool // one was turned down: until the turn ends each new line is a message of its own
	ended   bool // the turn is over: what is left goes out together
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
	if c.refused && c.open || c.frozen {
		c.deliverOwed()
		return
	}
	groups := Split(c.Lines(), c.limit, c.headers...)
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
		kept := len(groups[len(groups)-1])
		if c.Live != "" {
			kept--
		}
		c.keepLast(kept)
	}
	c.shown = len(c.Rows)
}

// Refuse makes the platform turn down every edit from here on. The bubble keeps
// what it shows, so only the lines it lacks still have to go out, each once:
// together below it when its edit is turned down, later ones each in a message
// of their own, and what is left when the turn ends together again. The live
// line says what happens now, so it always goes out.
func (c *Card) Refuse() {
	c.refused = true
}

func (c *Card) deliverOwed() {
	c.settleHeader() // the header takes the live line's place
	var owed [][]string
	if c.open {
		c.Writes++ // the edit that was turned down
		c.keepLast(len(c.Rows) - c.shown)
	}
	if c.open || c.ended {
		owed = Split(c.Lines(), c.limit, c.headers...)
	} else {
		for _, line := range c.Lines() {
			if line != Gap {
				owed = append(owed, []string{line})
			}
		}
	}
	c.Writes += len(owed)
	c.Bubbles = append(c.Bubbles, owed...)
	c.Buffer, c.open, c.frozen = Buffer{}, false, true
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
	if len(Split(renamed, c.limit, c.headers...)) > len(Split(c.Lines(), c.limit, c.headers...)) {
		return false
	}
	c.Live = line
	return true
}

// Close ends the bubble because other output lands below it. The write that
// happens on close anyway drops the live line. With no rows there is nothing to
// write: a delivered bubble holding only the live line is left as it is (never
// an empty box, never a delete) and an undelivered live line is never sent. A
// header still waiting for its first row goes to the next bubble with it.
func (c *Card) Close() {
	c.DropLive()
	if len(c.Rows) > 0 {
		c.Deliver()
	}
	c.Buffer, c.open = Buffer{header: c.header}, false
}

// Cancel is the end-of-turn drain: it delivers every line no message shows yet,
// in as few messages as fit, and brings the open bubble up to date, both
// without the live line. A card that is up to date is not written again. What a
// stopped or replaced turn still delivers is the pump's call.
func (c *Card) Cancel() {
	c.ended = true
	c.DropLive()
	c.settleHeader()
	if c.open && slices.Equal(c.Rows, c.Bubbles[len(c.Bubbles)-1]) {
		return
	}
	if len(c.Rows) > 0 { // without an open bubble none of them was sent
		c.Deliver()
	}
}

// CheckBubble reports the first way lines break the card contract. isLive
// recognises the live line's text, isHeader a batch header's.
func CheckBubble(lines []string, isLive, isHeader func(string) bool) error {
	if len(lines) == 0 {
		return errors.New("empty bubble")
	}
	if lines[0] == Gap || lines[len(lines)-1] == Gap {
		return errors.New("blank line at the edge of a bubble")
	}
	for i, line := range lines {
		if i > 0 && isHeader(line) && lines[i-1] != Gap {
			return errors.New("header is not the first line of its batch")
		}
		if i == len(lines)-1 {
			break
		}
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
