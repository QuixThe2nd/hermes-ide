package editrollback

import (
	"slices"
	"testing"
)

func TestHandovers(t *testing.T) {
	for _, c := range loadCases(t).Handovers {
		if got := HandsOver(c.Draining, c.Replying, c.Confirmed); got != c.HandsOver {
			t.Errorf("%s: hands over %v, want %v", c.Name, got, c.HandsOver)
		}
	}
}

func TestRefusals(t *testing.T) {
	for _, c := range loadCases(t).Refusals {
		if got := Refuses(c.Draining, c.Successor); got != c.Refuses {
			t.Errorf("%s: refuses %v, want %v", c.Name, got, c.Refuses)
		}
	}
}

// successor is the gateway that takes over during a restart. It reads the
// saved conversation, and knows nothing of a reply that still runs in the old
// gateway.
func (c *chat) successor() *chat {
	return &chat{rows: slices.Clone(c.rows), nextID: c.nextID, ledger: c.recovery()}
}

func TestAnEditDuringARestartIsAppliedOnce(t *testing.T) {
	for _, c := range []struct {
		name   string
		second func(*chat)
	}{
		{"after the reply", func(c *chat) { c.turn("10", "old", true) }},
		{"before the message was saved", func(c *chat) { c.start("10", "old") }},
		{"while a tool runs", func(c *chat) { c.start("10", "old"); c.save(); c.useTool() }},
	} {
		t.Run(c.name, func(t *testing.T) {
			old := &chat{}
			old.turn("9", "first", false)
			c.second(old)

			applies := []*chat{old}
			if HandsOver(true, old.reply != nil, false) {
				applies = append(applies, old.successor())
			}
			last := applies[len(applies)-1]
			last.editNow(t, "10", "new")
			if last != old && old.reply != nil {
				t.Error("the old reply goes on after the rollback")
			}

			// The edited message is new work, so the successor answers it.
			answers := last.successor()
			for _, gateway := range applies {
				for _, edit := range gateway.ran {
					answers.turn(edit.MessageID, edit.Text, false)
				}
			}
			wantTexts(t, answers, "first", "answer to first", "new", "answer to new")
		})
	}
}

// TestAnEditDuringARestartIsRunOrRefused has a draining gateway, which starts
// no reply itself: what it has rolled back is run by a successor or not at all.
func TestAnEditDuringARestartIsRunOrRefused(t *testing.T) {
	for _, c := range []struct {
		successor bool
		kept      string
	}{{true, "new"}, {false, "old"}} {
		last := &chat{}
		last.turn("9", "first", false)
		last.start("10", "old")
		last.save()
		if Refuses(true, c.successor) {
			last.finish()
		} else {
			last.editNow(t, "10", "new")
			last = last.successor()
			if c.successor {
				last.turn("10", "new", false)
			}
		}
		wantTexts(t, last, "first", "answer to first", c.kept, "answer to "+c.kept)
	}
}
