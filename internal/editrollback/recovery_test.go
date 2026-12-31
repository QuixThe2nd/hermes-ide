package editrollback

import (
	"maps"
	"slices"
	"testing"
)

// died is what a step panics with when the gateway dies before it.
type died struct{}

func (c *chat) step() {
	if c.dies--; c.dies == 0 {
		panic(died{})
	}
	if c.command--; c.command == 0 {
		c.commanded = true
	}
}

// survives reports whether the gateway lived through some work. A gateway that
// died leaves the saved conversation and the ledger, and no reply in progress.
func (c *chat) survives(work func()) (alive bool) {
	defer func() {
		if reason := recover(); reason != nil {
			if _, expected := reason.(died); !expected {
				panic(reason)
			}
			c.reply, c.replyID, c.dies = nil, "", 0
		}
	}()
	work()
	c.dies = 0
	return true
}

func firstActive(rows []Row) int64 {
	if i := slices.IndexFunc(rows, func(row Row) bool { return row.Active }); i >= 0 {
		return rows[i].ID
	}
	return 0
}

// undo is the gateway's side of /undo.
func (c *chat) undo(turns int) bool {
	row := Undone(c.rows, turns)
	if row == 0 {
		return false
	}
	c.step()
	before := c.recovery().Settle(Removed(c.rows, row, ""), "")
	if c.Rewind(row) != nil {
		c.ledger.Restore(before)
		return false
	}
	return true
}

// restart runs what recovery finds in the channel, given the newest text of
// every message in it, and returns the messages it ran. The author agrees to
// whatever is asked.
func (c *chat) restart(t *testing.T, texts map[string]string) []string {
	t.Helper()
	due := c.recovery().Scan(slices.SortedFunc(maps.Keys(texts), byAge))
	for _, id := range due {
		c.ledger.Attempt(id)
		if !c.ledger.Records[id].Reopened {
			c.start(id, texts[id])
			c.finish()
			continue
		}
		edit := newEdit(id, texts[id])
		edit.Unanswered = true
		switch p := c.decide(edit); p.decision.Action {
		case Run:
			c.start(id, edit.Text)
		case RollBack, Confirm:
			if !c.apply(p) {
				t.Fatalf("recovery could not apply the edit of %s: %q", id, c.said)
			}
		default:
			t.Fatalf("the edit of %s is owed an answer and got %+v", id, p.decision)
		}
		c.finish()
	}
	return due
}

// stopLater leaves a later message whose reply was stopped, so recovery would
// run it.
func (c *chat) stopLater() {
	c.turn("10", "old", false)
	c.start("11", "second")
	c.save()
	c.reply, c.replyID = nil, ""
}

func TestAGatewayThatDiesDuringARollback(t *testing.T) {
	for _, c := range []struct {
		name  string
		later map[string]string // what was sent after the edited message
		build func(*chat)
	}{
		{"an idle conversation", nil, func(c *chat) { c.turn("10", "old", true) }},
		{"a reply in progress", nil, func(c *chat) { c.start("10", "old"); c.save() }},
		{"a reply that has saved nothing", nil, func(c *chat) { c.start("10", "old") }},
		{"an unanswered later message", map[string]string{"11": "second"}, (*chat).stopLater},
		{"a later reply in progress", map[string]string{"11": "second", "12": "third", "13": "fourth"}, func(c *chat) {
			c.stopLater()
			c.start("12", "third")
			c.save()
			c.useTool()
			c.steer("13", "fourth")
		}},
		{"a message carried by a summary", nil, func(c *chat) {
			c.turn("10", "old", false)
			saved := c.rows[2]
			c.rows[2].Active, c.rows[3].Active = false, false
			c.add(saved)
		}},
	} {
		t.Run(c.name, func(t *testing.T) {
			recovered := 0
			for dies, alive := 1, false; !alive; dies++ {
				s := &chat{}
				s.turn("9", "first", false)
				c.build(s)
				rows, records := s.active(), maps.Clone(s.recovery().Records)
				p := s.decide(newEdit("10", "new"))
				s.dies = dies
				alive = s.survives(func() { s.apply(p); s.finish() })
				if !alive && !s.ledger.Records["10"].Reopened {
					if !maps.Equal(s.ledger.Records, records) || !slices.Equal(s.active(), rows) {
						t.Errorf("dying before step %d left half a rollback: %q, %v", dies, s.active(), s.ledger.Records)
					}
					continue // as if there had been no edit
				}
				texts := map[string]string{"9": "first", "10": "new", "14": "missed"}
				maps.Copy(texts, c.later)
				want := []string{"10", "14"}
				if alive {
					want = want[1:]
				} else {
					recovered++
				}
				if ran := s.restart(t, texts); !slices.Equal(ran, want) {
					t.Errorf("dying before step %d: recovery ran %v, want %v", dies, ran, want)
				}
				wantTexts(t, s, "first", "answer to first", "new", "answer to new", "missed", "answer to missed")
				if again := s.restart(t, texts); len(again) != 0 {
					t.Errorf("dying before step %d: recovery ran %v a second time", dies, again)
				}
			}
			if recovered < 4 {
				t.Errorf("only %d crashes came after the ledger was settled", recovered)
			}
		})
	}
}

func TestAGatewayThatDiesDuringUndo(t *testing.T) {
	texts := map[string]string{"9": "first", "10": "old", "11": "second"}
	for dies, alive := 1, false; !alive; dies++ {
		s := &chat{}
		s.turn("9", "first", false)
		s.stopLater()
		if !s.recovery().Due("11") {
			t.Fatal("a stopped reply counts as an answer")
		}
		settled := dies > 1 // dying before the first step is dying before the command
		s.dies = dies
		alive = s.survives(func() { s.undo(1) })
		if s.ledger.Due("11") == settled {
			t.Errorf("dying before step %d: the removed message is due: %v", dies, !settled)
		}
		if ran := s.restart(t, texts); settled && len(ran) != 0 {
			t.Errorf("dying before step %d: recovery ran %v", dies, ran)
		}
	}

	s := &chat{unwritable: true}
	s.stopLater()
	if s.undo(1) || !s.recovery().Due("11") {
		t.Error("an undo that failed settled the message it did not remove")
	}
}

func TestARerunThatKeepsFailingIsNotTriedForever(t *testing.T) {
	s := &chat{}
	s.turn("9", "first", false)
	s.turn("10", "old", false)
	s.turn("11", "second", false)
	s.recovery().Settle([]string{"11"}, "10")
	for attempt := range s.ledger.Limit {
		if due := s.ledger.Scan([]string{"9", "10", "11"}); !slices.Equal(due, []string{"10"}) {
			t.Fatalf("attempt %d runs %v", attempt+1, due)
		}
		s.ledger.Attempt("10")
		s.ledger.Settle(nil, "10") // another edit does not start the count again
	}
	if s.ledger.Due("10") {
		t.Error("the attempt limit does not hold for an edited message")
	}
	if s.ledger.Answer("10"); s.ledger.Cursor != "11" {
		t.Errorf("answering an older message moved the cursor to %s", s.ledger.Cursor)
	}
}

func TestLedgerCases(t *testing.T) {
	for _, c := range loadCases(t).Ledgers {
		ledger := &Ledger{Limit: 2, Records: map[string]Record{}}
		var before map[string]*Record
		for _, step := range c.Steps {
			switch ids := step[1:]; step[0] {
			case "answer":
				ledger.Answer(ids[0])
			case "attempt":
				ledger.Attempt(ids[0])
			case "settle": // the edited message first, then the removed ones
				before = ledger.Settle(ids[1:], ids[0])
			case "restore":
				ledger.Restore(before)
			default:
				t.Fatalf("%s: unknown step %q", c.Name, step[0])
			}
		}
		due := []string{}
		for _, id := range []string{"9", "10", "11"} {
			if ledger.Due(id) {
				due = append(due, id)
			}
		}
		if !slices.Equal(due, c.Due) || ledger.Cursor != c.Cursor {
			t.Errorf("%s: due %v from %q, want %v from %q", c.Name, due, ledger.Cursor, c.Due, c.Cursor)
		}
	}
}

func TestRemovedCases(t *testing.T) {
	for _, c := range loadCases(t).Removals {
		rows := rowsOf(c.Rows)
		row := Undone(rows, c.Turns)
		if got := Removed(rows, row, c.Edited); row != c.RowID || !slices.Equal(got, c.Removed) {
			t.Errorf("%s: %d turns from row %d remove %q, want %q from row %d", c.Name, c.Turns, row, got, c.Removed, c.RowID)
		}
	}
}
