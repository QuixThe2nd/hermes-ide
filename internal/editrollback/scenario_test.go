package editrollback

import (
	"errors"
	"fmt"
	"maps"
	"math/rand/v2"
	"reflect"
	"slices"
	"strings"
	"testing"
)

// chat is a small conversation that behaves the way the gateway does: a turn
// saves its message some time after it starts, tool calls and replies follow,
// and a message sent meanwhile waits or is steered into the running reply.
type chat struct {
	rows    []Row
	nextID  int64
	reply   *Running
	replyID string
	replies int
	text    string            // what the running reply was asked
	echoed  map[string]string // messages named inside that text, after /retry
	saved   bool              // whether the running reply has saved its message

	said        []string
	interrupted bool // whether the last edit cut a reply off
	released    int
	ran         []Edit

	// faults
	taken       bool // another turn owns the session by the time the reply is stopped
	stuck       bool // the reply is cut off but goes on writing
	unreadable  bool
	unwritable  bool
	unsettled   bool        // the ledger cannot be written
	dies        int         // the gateway dies before this many more steps are done, 0 for never
	command     int         // a command takes the session over this many steps from now, 0 for never
	whileEnding func(*chat) // what the reply still does before it stops
	commanded   bool        // whether a command has taken the session over

	current Edit     // the edit being rolled back to
	stopped []string // the messages of the reply that was cut off
	ledger  *Ledger
	settled map[string]*Record // what Settle replaced
}

const author = "7"

func (c *chat) add(row Row) int64 {
	c.nextID++
	row.ID, row.Active = c.nextID, true
	c.rows = append(c.rows, row)
	return row.ID
}

// start begins a reply to a message without saving anything yet.
func (c *chat) start(id, text string) {
	c.replies++
	c.replyID = fmt.Sprintf("reply-%d", c.replies)
	c.reply = &Running{
		MessageID: id, Parts: map[string]string{id: Digest(text)}, Steered: map[string]string{}, Author: author,
	}
	c.text, c.echoed, c.saved = text, nil, false
}

func (c *chat) save() {
	if c.reply == nil || c.saved {
		return
	}
	c.saved = true
	c.add(Row{
		Turn: len(c.echoed) == 0, MessageID: c.reply.MessageID, Parts: c.reply.Parts, Steered: c.echoed,
		Author: c.reply.Author, Text: c.text,
	})
}

func (c *chat) useTool() {
	c.reply.Tools = true
	c.add(Row{Tools: true, Text: "tool call"})
}

func (c *chat) steer(id, text string) {
	c.reply.Steered[id] = Digest(text)
	c.add(Row{Steered: map[string]string{id: Digest(text)}, Text: text})
}

func (c *chat) finish() {
	c.step()
	c.save()
	c.step()
	c.add(Row{Text: "answer to " + c.text})
	for _, id := range c.reply.named() {
		c.recovery().Answer(id)
	}
	c.reply, c.replyID = nil, ""
}

func (r *Running) named() []string {
	ids := slices.AppendSeq(slices.Collect(maps.Keys(r.Parts)), maps.Keys(r.Steered))
	return slices.DeleteFunc(ids, func(id string) bool { return id == "" })
}

func (c *chat) recovery() *Ledger {
	if c.ledger == nil {
		c.ledger = &Ledger{Limit: 3, Records: map[string]Record{}}
	}
	return c.ledger
}

// retry removes the newest turn and sends its text again as a new message that
// the platform knows nothing about. Messages next to each other go as one.
func (c *chat) retry() bool {
	last := len(c.rows) - 1
	for last >= 0 && !(c.rows[last].Active && c.rows[last].asks()) {
		last--
	}
	if last < 0 {
		return false
	}
	first := last
	for first > 0 && c.rows[first-1].Active && c.rows[first-1].asks() {
		first--
	}
	parts, writer := Retried(c.rows)
	var texts []string
	echoed := map[string]string{}
	for _, row := range c.rows[first : last+1] {
		texts = append(texts, row.Text)
		maps.Copy(echoed, row.Steered)
	}
	c.rows = append([]Row(nil), c.rows[:first]...)
	c.start("", strings.Join(texts, "\n\n"))
	c.reply.Parts, c.reply.Author, c.echoed = parts, writer, echoed
	return true
}

// turn runs one message from start to end.
func (c *chat) turn(id, text string, tools bool) {
	c.start(id, text)
	c.save()
	if tools {
		c.useTool()
	}
	c.finish()
}

// notice is a background turn: bookkeeping, not a message a person sent.
func (c *chat) notice(text string) {
	c.add(Row{Text: text})
	c.add(Row{Text: "answer to the notice"})
}

// compact folds every active row into one summary.
func (c *chat) compact() {
	for i := range c.rows {
		c.rows[i].Active = false
	}
	c.add(Row{Text: "summary"})
}

func (c *chat) active() []string {
	var texts []string
	for _, row := range c.rows {
		if row.Active {
			texts = append(texts, row.Text)
		}
	}
	return texts
}

func (c *chat) Stop() error {
	c.step()
	c.stopped = nil
	if c.taken {
		return errors.New("another turn is running")
	}
	if c.interrupted = c.reply != nil; c.interrupted {
		c.stopped = c.reply.named()
	}
	if c.stuck {
		return errors.New("still writing")
	}
	if c.whileEnding != nil {
		c.whileEnding(c)
	}
	c.reply, c.replyID = nil, ""
	return nil
}

func (c *chat) Interrupted() bool { return c.interrupted }
func (c *chat) Taken() bool       { return c.commanded }

func (c *chat) Load() ([]Row, error) {
	c.step()
	if c.unreadable {
		return nil, errors.New("unreadable")
	}
	return append([]Row(nil), c.rows...), nil
}

func (c *chat) Settle(removed []string) error {
	c.step()
	if c.unsettled {
		return errors.New("the ledger is locked")
	}
	c.settled = c.recovery().Settle(append(removed, c.stopped...), c.current.MessageID)
	return nil
}

func (c *chat) Restore() { c.recovery().Restore(c.settled) }
func (c *chat) Drop()    { c.recovery().Settle([]string{c.current.MessageID}, "") }

func (c *chat) Rewind(rowID int64) error {
	c.step()
	if c.unwritable {
		return errors.New("unwritable")
	}
	for i, row := range c.rows {
		if row.ID == rowID && row.Active {
			kept := append([]Row(nil), c.rows[:i]...)
			c.rows = kept
			return nil
		}
	}
	return errors.New("no such row")
}

func (c *chat) Say(text string) {
	c.step()
	c.said = append(c.said, text)
}
func (c *chat) Release() { c.released++ }

func (c *chat) Run() {
	c.step()
	c.ran = append(c.ran, c.current)
	c.start(c.current.MessageID, c.current.Text)
}

func newEdit(id, text string) Edit {
	return Edit{MessageID: id, Author: author, Digest: Digest(text), Text: text}
}

// pending is a decision together with the conversation it was made on.
type pending struct {
	edit     Edit
	decision Decision
	seen     Snapshot
	running  *Running
	turn     string
}

func (c *chat) decide(edit Edit) pending {
	decision := Decide(edit, c.rows, c.reply)
	return pending{edit: edit, decision: decision, seen: Take(c.rows, decision, c.replyID)}
}

// apply is the gateway's side of a rollback: refuse a conversation that has
// changed before stopping anything, then carry it out.
func (c *chat) apply(p pending) bool {
	if p.seen.Changed(c.rows, Decide(p.edit, c.rows, c.reply), c.replyID) {
		c.Say(ChangedText(false))
		return false
	}
	c.current, c.interrupted, c.commanded = p.edit, false, false
	return Rollback(p.edit, p.seen, c.reply, c.replyID, c)
}

func (c *chat) editNow(t *testing.T, id, text string) {
	t.Helper()
	p := c.decide(newEdit(id, text))
	if p.decision.Action != RollBack {
		t.Fatalf("edit of %s is not applied at once: %+v", id, p.decision)
	}
	if !c.apply(p) {
		t.Fatalf("edit of %s was refused: %q", id, c.said)
	}
}

func wantTexts(t *testing.T, c *chat, want ...string) {
	t.Helper()
	if got := c.active(); !reflect.DeepEqual(got, want) {
		t.Errorf("conversation is %q, want %q", got, want)
	}
}

func TestEditingTheSameMessageTwice(t *testing.T) {
	c := &chat{}
	c.turn("9", "first", false)
	c.turn("10", "old", true)

	c.editNow(t, "10", "better")
	c.finish()
	c.editNow(t, "10", "best")
	c.finish()

	wantTexts(t, c, "first", "answer to first", "best", "answer to best")
	if want := []string{DoneText(true), DoneText(false)}; !reflect.DeepEqual(c.said, want) {
		t.Errorf("said %q, want %q", c.said, want)
	}
	if again := c.decide(newEdit("10", "best")); again.decision.Action != Ignore {
		t.Errorf("the same edit delivered again is acted on: %+v", again.decision)
	}
}

func TestEditingWhileTheReplyRuns(t *testing.T) {
	for _, c := range []struct {
		name      string
		before    func(*chat)
		meanwhile func(*chat)
		tools     bool
	}{
		{"before anything was saved", func(*chat) {}, nil, false},
		{"after the message was saved", (*chat).save, nil, false},
		{"while a tool runs", func(c *chat) { c.save(); c.useTool() }, nil, true},
		{
			"the message is saved while the reply stops",
			func(*chat) {},
			func(c *chat) { c.save(); c.useTool() },
			true,
		},
		{
			"the answer is saved while the reply stops",
			(*chat).save,
			func(c *chat) { c.add(Row{Text: "partial answer"}) },
			false,
		},
	} {
		t.Run(c.name, func(t *testing.T) {
			s := &chat{whileEnding: c.meanwhile}
			s.turn("9", "first", false)
			s.start("10", "old")
			c.before(s)
			s.editNow(t, "10", "new")
			s.whileEnding = nil
			s.finish()
			wantTexts(t, s, "first", "answer to first", "new", "answer to new")
			if want := []string{DoneText(c.tools)}; !reflect.DeepEqual(s.said, want) {
				t.Errorf("said %q, want %q", s.said, want)
			}
		})
	}
}

func TestOlderTurnWaitsForTheAuthor(t *testing.T) {
	build := func() (*chat, pending) {
		c := &chat{}
		c.turn("10", "old", false)
		c.turn("11", "second", true)
		c.notice("[process finished]")
		c.turn("12", "third", false)
		return c, c.decide(newEdit("10", "new"))
	}

	t.Run("asking changes nothing", func(t *testing.T) {
		c, p := build()
		fresh, _ := build()
		want := Decision{Action: Confirm, RowID: 1, Later: 2, Tools: true}
		if p.decision != want {
			t.Fatalf("decision %+v, want %+v", p.decision, want)
		}
		if !reflect.DeepEqual(c, fresh) {
			t.Error("deciding changed the conversation")
		}
	})

	t.Run("confirmed", func(t *testing.T) {
		c, p := build()
		if !c.apply(p) {
			t.Fatalf("refused: %q", c.said)
		}
		c.finish()
		wantTexts(t, c, "new", "answer to new")
	})

	for name, change := range map[string]func(*chat){
		"another message was sent":    func(c *chat) { c.turn("13", "fourth", false) },
		"another message is running":  func(c *chat) { c.start("13", "fourth") },
		"a notice was handled":        func(c *chat) { c.notice("[process finished]") },
		"the last turn was undone":    func(c *chat) { c.rows = c.rows[:7] },
		"the message was undone":      func(c *chat) { c.rows = nil },
		"the message was summarised":  func(c *chat) { c.compact() },
		"a newer edit was applied":    func(c *chat) { c.apply(c.decide(newEdit("12", "other"))) },
		"a saved message was changed": func(c *chat) { c.rows[2].Text = "rewritten" },
	} {
		t.Run("refused after "+name, func(t *testing.T) {
			c, p := build()
			change(c)
			before, ran, running := c.active(), len(c.ran), c.reply
			if c.apply(p) {
				t.Fatal("a stale confirmation was carried out")
			}
			if len(c.ran) != ran || !slices.Equal(c.active(), before) {
				t.Error("a refused confirmation changed the conversation")
			}
			if c.reply != running {
				t.Error("a refused confirmation stopped the reply in progress")
			}
			if last := c.said[len(c.said)-1]; last != ChangedText(false) {
				t.Errorf("said %q", last)
			}
		})
	}
}

func TestConfirmingWhileTheSameReplyRuns(t *testing.T) {
	c := &chat{}
	c.turn("10", "old", false)
	c.start("11", "second")
	p := c.decide(newEdit("10", "new"))
	if p.decision.Action != Confirm || p.decision.Later != 1 {
		t.Fatalf("decision %+v", p.decision)
	}
	// The reply goes on while the author reads the question.
	c.save()
	c.useTool()
	if !c.apply(p) {
		t.Fatalf("refused: %q", c.said)
	}
	c.finish()
	wantTexts(t, c, "new", "answer to new")
	if want := []string{DoneText(true)}; !reflect.DeepEqual(c.said, want) {
		t.Errorf("said %q, want %q", c.said, want)
	}
}

func TestMessagesThatCannotBeCutOut(t *testing.T) {
	for _, c := range []struct {
		name   string
		build  func(*chat)
		reason string
	}{
		{"folded into a summary", func(c *chat) { c.turn("10", "old", false); c.compact() }, Compacted},
		{"steered into the running reply", func(c *chat) { c.start("9", "x"); c.steer("10", "old") }, Steered},
		{"steered into a finished reply", func(c *chat) {
			c.start("9", "x")
			c.save()
			c.steer("10", "old")
			c.finish()
		}, Steered},
		{"merged with another message", func(c *chat) {
			c.add(Row{Turn: true, MessageID: "9", Parts: map[string]string{"9": "a", "10": "b"}, Text: "x\nold"})
		}, Merged},
	} {
		s := &chat{}
		c.build(s)
		got := s.decide(newEdit("10", "new")).decision
		if want := (Decision{Action: Explain, Reason: c.reason}); got != want {
			t.Errorf("%s: %+v, want %+v", c.name, got, want)
		}
		if text := ExplainText(got.Reason); !strings.Contains(text, "Nothing was changed.") || strings.Contains(text, ": ,") {
			t.Errorf("%s: explained as %q", c.name, text)
		}
	}
}

func TestEditingAMessageAfterRetry(t *testing.T) {
	for _, c := range []struct {
		name  string
		build func(*chat)
	}{
		{"a plain message", func(c *chat) { c.turn("10", "old", true) }},
		{"a message that ran again before", func(c *chat) { c.turn("10", "old", false); c.retry(); c.finish() }},
		{"an edited message", func(c *chat) {
			c.turn("10", "older", false)
			c.current = newEdit("10", "old")
			c.rows = c.rows[:2]
			c.Run()
			c.finish()
		}},
		{"a message carried by a summary", func(c *chat) {
			c.turn("10", "old", false)
			saved := c.rows[2]
			c.rows[2].Active, c.rows[3].Active = false, false
			saved.Text = "summary\n\nold"
			c.add(saved)
		}},
	} {
		t.Run(c.name, func(t *testing.T) {
			for _, moment := range []string{"running", "saved", "answered"} {
				s := &chat{}
				s.turn("9", "first", false)
				c.build(s)
				if !s.retry() || s.reply.MessageID != "" || s.reply.Author != author {
					t.Fatalf("retried as %+v", s.reply)
				}
				if moment != "running" {
					s.save()
				}
				if moment == "answered" {
					s.finish()
				}
				if older := s.decide(newEdit("9", "new")).decision; older.Action != Confirm || older.Later != 1 {
					t.Errorf("%s: an older message is decided as %+v", moment, older)
				}
				s.editNow(t, "10", "new")
				s.finish()
				if got := s.active(); !slices.Equal(got, []string{"first", "answer to first", "new", "answer to new"}) {
					t.Errorf("%s: conversation is %q", moment, got)
				}
			}
		})
	}
}

func TestFailuresNeverRunTheEditOnOldHistory(t *testing.T) {
	for _, c := range []struct {
		name    string
		break_  func(*chat)
		running bool
		said    string
	}{
		{"another turn took the session", func(c *chat) { c.taken = true }, true, FailedText(false)},
		{"the reply will not stop", func(c *chat) { c.stuck = true }, true, FailedText(true)},
		{"stopping fails when idle", func(c *chat) { c.stuck = true }, false, FailedText(false)},
		{"reading fails when idle", func(c *chat) { c.unreadable = true }, false, FailedText(false)},
		{"reading fails after stopping", func(c *chat) { c.unreadable = true }, true, FailedText(true)},
		{"rewinding fails when idle", func(c *chat) { c.unwritable = true }, false, FailedText(false)},
		{"rewinding fails after stopping", func(c *chat) { c.unwritable = true }, true, FailedText(true)},
		{"the ledger cannot be written", func(c *chat) { c.unsettled = true }, false, FailedText(false)},
	} {
		t.Run(c.name, func(t *testing.T) {
			s := &chat{}
			s.turn("9", "first", false)
			s.start("10", "old")
			s.save()
			if !c.running {
				s.finish()
			}
			before, ledger := s.active(), maps.Clone(s.recovery().Records)
			p := s.decide(newEdit("10", "new"))
			c.break_(s)
			if s.apply(p) || len(s.ran) != 0 {
				t.Fatal("the edited text ran after a failure")
			}
			if !slices.Equal(s.active(), before) {
				t.Error("a failed rollback changed the conversation")
			}
			if !maps.Equal(s.recovery().Records, ledger) {
				t.Errorf("a failed rollback changed the ledger: %v, want %v", s.ledger.Records, ledger)
			}
			if !reflect.DeepEqual(s.said, []string{c.said}) || s.released != 1 {
				t.Errorf("said %q, released %d times", s.said, s.released)
			}
		})
	}
}

// TestACommandEndsTheEdit has /stop arrive during each step of a rollback.
func TestACommandEndsTheEdit(t *testing.T) {
	texts := map[string]string{"9": "first", "10": "new"}
	for _, running := range []bool{false, true} {
		for step, during := range []string{"stopping", "reading", "settling", "rewinding", "telling", "running"} {
			s := &chat{}
			s.turn("9", "first", false)
			s.start("10", "old")
			s.save()
			if !running {
				s.finish()
			}
			before := s.active()
			p := s.decide(newEdit("10", "new"))
			s.command = step + 1
			applied := s.apply(p)
			if during == "running" {
				if !applied {
					t.Error("a command stopped an edit that was already running")
				}
				continue
			}
			cut := during == "rewinding" || during == "telling"
			if applied || len(s.ran) != 0 || s.said[len(s.said)-1] != TakenText(cut) || s.released != 1 {
				t.Errorf("%s: applied %v, ran %v, said %q, released %d times", during, applied, s.ran, s.said, s.released)
			}
			if want := map[bool][]string{false: before, true: before[:2]}[cut]; !slices.Equal(s.active(), want) {
				t.Errorf("%s: conversation is %q, want %q", during, s.active(), want)
			}
			if ran := s.restart(t, texts); len(ran) != 0 {
				t.Errorf("%s: a restart ran %v", during, ran)
			}
		}
	}
}

// TestRandomConversations drives long random conversations and checks what must
// hold after every edit, whatever came before it.
func TestRandomConversations(t *testing.T) {
	outcomes := map[string]int{}
	for seed := range uint64(400) {
		random := rand.New(rand.NewPCG(seed, 0))
		c := &chat{}
		texts := map[string]string{} // newest text of every message
		var asked []pending
		for step := range 60 {
			id := fmt.Sprintf("%d", 100+step)
			text := "message " + id
			switch random.IntN(10) {
			case 0, 1:
				if c.reply == nil {
					texts[id] = text
					c.start(id, text)
				}
			case 2:
				if c.reply != nil {
					c.save()
				}
			case 3:
				if c.reply != nil && c.saved {
					c.useTool()
				}
			case 4:
				if c.reply != nil && c.saved {
					texts[id] = text
					c.steer(id, text)
				}
			case 5:
				if c.reply != nil {
					c.finish()
				}
			case 6:
				if c.reply == nil && random.IntN(4) == 0 {
					c.compact()
				}
			case 7:
				if len(asked) > 0 {
					p := asked[random.IntN(len(asked))]
					outcomes[checkApply(t, seed, step, c, p, texts, random)]++
				}
			case 8:
				target := anyMessage(random, texts)
				if target == "" {
					continue
				}
				edit := newEdit(target, fmt.Sprintf("edit %d of %s", step, target))
				before := c.active()
				p := c.decide(edit)
				if !slices.Equal(c.active(), before) {
					t.Fatalf("seed %d step %d: deciding changed the conversation", seed, step)
				}
				outcomes[p.decision.Action]++
				switch p.decision.Action {
				case RollBack:
					outcomes[checkApply(t, seed, step, c, p, texts, random)]++
				case Confirm:
					asked = append(asked, p)
				}
			case 9:
				if c.reply == nil && c.retry() {
					outcomes["retried"]++
				}
			}
			checkConversation(t, seed, step, c)
		}
	}
	for _, outcome := range []string{Ignore, Explain, Confirm, RollBack, "applied", "refused", "failed", "taken", "retried"} {
		if outcomes[outcome] == 0 {
			t.Errorf("no random conversation reached %q: %v", outcome, outcomes)
		}
	}
}

func anyMessage(random *rand.Rand, texts map[string]string) string {
	var ids []string
	for id := 100; id < 160; id++ {
		if name := fmt.Sprintf("%d", id); texts[name] != "" {
			ids = append(ids, name)
		}
	}
	if len(ids) == 0 {
		return ""
	}
	return ids[random.IntN(len(ids))]
}

// checkApply carries out a decision, sometimes with a fault or a command that
// arrives meanwhile, and checks that the conversation is either rolled back to
// the message or left alone.
func checkApply(t *testing.T, seed uint64, step int, c *chat, p pending, texts map[string]string, random *rand.Rand) string {
	t.Helper()
	fault := random.IntN(15)
	c.stuck, c.unreadable, c.unwritable, c.taken, c.unsettled = fault == 0, fault == 1, fault == 2, fault == 3, fault == 4
	if random.IntN(5) == 0 {
		c.command = 1 + random.IntN(6)
	}
	defer func() {
		c.stuck, c.unreadable, c.unwritable, c.taken, c.unsettled, c.command = false, false, false, false, false, 0
	}()

	before, ran, said, ledger := c.active(), len(c.ran), len(c.said), maps.Clone(c.recovery().Records)
	held := Removed(c.rows, firstActive(c.rows), "")
	later := Decide(p.edit, c.rows, c.reply).Later
	applied := c.apply(p)
	if strings.HasPrefix(c.said[len(c.said)-1], TakenText(false)) {
		cut, after := c.said[len(c.said)-1] == TakenText(true), c.active()
		if applied || len(c.ran) != ran || !c.commanded || c.ledger.Due(p.edit.MessageID) {
			t.Fatalf("seed %d step %d: a command did not end the edit", seed, step)
		}
		if !cut && len(after) != len(before) || !slices.Equal(after, before[:len(after)]) {
			t.Fatalf("seed %d step %d: a command left %q of %q, cut %v", seed, step, after, before, cut)
		}
		records := maps.Clone(c.ledger.Records)
		delete(records, p.edit.MessageID)
		delete(ledger, p.edit.MessageID)
		if !cut && !maps.Equal(records, ledger) {
			t.Fatalf("seed %d step %d: an edit that a command ended changed the ledger", seed, step)
		}
		return "taken"
	}
	if len(c.said) != said+1 {
		t.Fatalf("seed %d step %d: an edit was answered %d times", seed, step, len(c.said)-said)
	}
	if !applied {
		if len(c.ran) != ran || !slices.Equal(c.active(), before) {
			t.Fatalf("seed %d step %d: a refused edit changed the conversation", seed, step)
		}
		if !maps.Equal(c.ledger.Records, ledger) {
			t.Fatalf("seed %d step %d: a refused edit changed the ledger", seed, step)
		}
		if strings.HasPrefix(c.said[said], ChangedText(false)) {
			return "refused"
		}
		return "failed"
	}
	if later != p.decision.Later {
		t.Fatalf("seed %d step %d: removed %d later turns after asking about %d", seed, step, later, p.decision.Later)
	}
	after := c.active()
	if len(after) > len(before) || !slices.Equal(after, before[:len(after)]) {
		t.Fatalf("seed %d step %d: what came before the message changed", seed, step)
	}
	for _, row := range c.rows {
		if row.Active && row.holds(p.edit.MessageID) {
			t.Fatalf("seed %d step %d: the old message is still in the conversation", seed, step)
		}
	}
	if !c.ledger.Records[p.edit.MessageID].Reopened {
		t.Fatalf("seed %d step %d: the edited message counts as answered before it ran", seed, step)
	}
	kept := Removed(c.rows, firstActive(c.rows), "")
	for _, id := range held {
		if id != p.edit.MessageID && !slices.Contains(kept, id) && c.ledger.Due(id) {
			t.Fatalf("seed %d step %d: removed message %s would run again", seed, step, id)
		}
	}
	if c.reply == nil || c.reply.Parts[p.edit.MessageID] != p.edit.Digest {
		t.Fatalf("seed %d step %d: the edited message is not running", seed, step)
	}
	texts[p.edit.MessageID] = p.edit.Text
	return "applied"
}

// checkConversation holds at every moment: the model never sees two copies of
// one message, and an edit of a message it does see is never met with silence.
func checkConversation(t *testing.T, seed uint64, step int, c *chat) {
	t.Helper()
	copies := map[string]int{}
	for _, row := range c.rows {
		if !row.Active {
			continue
		}
		ids := map[string]string{}
		maps.Copy(ids, row.Parts)
		maps.Copy(ids, row.Steered)
		for id := range ids {
			copies[id]++
		}
	}
	for id, count := range copies {
		if count > 1 {
			t.Fatalf("seed %d step %d: message %s is in the conversation %d times", seed, step, id, count)
		}
		if got := Decide(newEdit(id, "never said"), c.rows, c.reply); got.Action == Ignore {
			t.Fatalf("seed %d step %d: an edit of message %s goes unanswered", seed, step, id)
		}
	}
}
