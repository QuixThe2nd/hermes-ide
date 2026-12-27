package editrollback

import (
	"cmp"
	"maps"
	"slices"
	"strings"
)

// After a restart the gateway runs the messages its recovery ledger does not
// count as answered. A rollback changes both the conversation and what the
// ledger should say about it, and the two are stored apart, so the order of the
// writes decides what a crash between them leaves behind:
//
//  1. The ledger is settled first, in one write: every removed message counts as
//     answered and the edited one as unanswered.
//  2. The conversation is rewound. If that fails, the ledger gets its old records
//     back.
//
// A crash before 1 leaves everything as it was. After 1 recovery finds the
// edited message alone and sends it through the same rollback again (see
// Edit.Unanswered), whether or not the rewind had happened.

// Run is the action for an edited message that is owed an answer when the
// conversation holds no older text of it: it runs like any other message.
const Run = "run"

// Removed names the platform messages that a rewind to a row takes out of the
// conversation, oldest first and without the edited one. A notice may borrow a
// message id to reply to, but it was not sent under it. Row 0 removes nothing.
func Removed(rows []Row, rowID int64, edited string) []string {
	var removed []string
	reached := false
	for _, row := range rows {
		reached = reached || row.ID == rowID
		if !reached || !row.Active {
			continue
		}
		var ids []string
		if row.Turn && len(row.Parts) == 0 {
			ids = append(ids, row.MessageID)
		}
		ids = slices.AppendSeq(ids, maps.Keys(row.Parts))
		ids = slices.AppendSeq(ids, maps.Keys(row.Steered))
		slices.Sort(ids)
		for _, id := range ids {
			if id != "" && id != edited && !slices.Contains(removed, id) {
				removed = append(removed, id)
			}
		}
	}
	return removed
}

// Undone finds the row that /undo of a number of turns rewinds to: the oldest
// one when there are fewer, 0 when there are none.
func Undone(rows []Row, turns int) int64 {
	var row int64
	for i := len(rows) - 1; i >= 0 && turns > 0; i-- {
		if rows[i].Active && rows[i].asks() {
			row = rows[i].ID
			turns--
		}
	}
	return row
}

// unanswered decides about an edit that recovery brings back although the model
// sees no older text of the message: its rerun did not get as far as an answer,
// or a crash came before it.
func unanswered(edit Edit, rows []Row, running *Running) Decision {
	if running != nil {
		_, part := running.Parts[edit.MessageID]
		_, steered := running.Steered[edit.MessageID]
		if part || steered || running.MessageID == edit.MessageID {
			return Decision{Action: Ignore} // it is being answered
		}
	}
	// A copy that nobody answered would be shown to the model twice.
	if i := newestTurn(edit, rows, true); i >= 0 && len(rows[i].Parts) <= 1 {
		if again := act(edit, rows, i, running); again.Action == RollBack {
			return again
		}
	}
	return Decision{Action: Run}
}

// Record is what the ledger knows about one message.
type Record struct {
	Answered bool
	Reopened bool // the answer it has was given to a text its author replaced
	Attempts int  // how often recovery ran it
}

// Ledger is the recovery ledger as far as a rollback depends on it. The Discord
// adapter keeps the same state in SQLite.
type Ledger struct {
	Limit   int // attempts recovery makes for one message
	Records map[string]Record
	Cursor  string // recovery reads the channel from the message after this one
}

// Answer records that a message has its answer. The cursor only moves forward:
// the answer to an edited message comes after those to newer ones, and going
// back to it would make recovery read them all again.
func (l *Ledger) Answer(id string) {
	record := l.Records[id]
	record.Answered, record.Reopened = true, false
	l.Records[id] = record
	if byAge(id, l.Cursor) > 0 {
		l.Cursor = id
	}
}

// byAge orders message ids, which are numbers that grow with time.
func byAge(a, b string) int {
	return cmp.Or(cmp.Compare(len(a), len(b)), strings.Compare(a, b))
}

// Attempt records that recovery runs a message.
func (l *Ledger) Attempt(id string) {
	record := l.Records[id]
	record.Attempts++
	l.Records[id] = record
}

// Settle counts the removed messages as answered and the reopened one as
// unanswered, and returns the records it replaced, nil for one there was not.
// Attempts stay counted and the cursor stays where it is.
func (l *Ledger) Settle(removed []string, reopened string) map[string]*Record {
	before := map[string]*Record{}
	for _, id := range append(slices.Clone(removed), reopened) {
		if _, done := before[id]; done || id == "" {
			continue
		}
		record, known := l.Records[id]
		before[id] = nil
		if known {
			before[id] = &record
		}
		l.Records[id] = Record{Answered: id != reopened, Reopened: id == reopened, Attempts: record.Attempts}
	}
	return before
}

// Restore puts back the records that Settle replaced.
func (l *Ledger) Restore(before map[string]*Record) {
	for id, record := range before {
		if record == nil {
			delete(l.Records, id)
		} else {
			l.Records[id] = *record
		}
	}
}

// Due reports whether recovery may run a message.
func (l *Ledger) Due(id string) bool {
	record := l.Records[id]
	return !record.Answered && record.Attempts < l.Limit
}

// Scan lists what recovery runs, given the messages of a channel, oldest first.
// Reopened messages are looked up by id, because they may lie before the cursor.
func (l *Ledger) Scan(channel []string) []string {
	var reopened, missed []string
	for i, id := range channel {
		switch {
		case !l.Due(id):
		case l.Records[id].Reopened:
			reopened = append(reopened, id)
		case i > slices.Index(channel, l.Cursor):
			missed = append(missed, id)
		}
	}
	return append(reopened, missed...)
}
