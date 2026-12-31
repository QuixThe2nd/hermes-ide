package editrollback

import "fmt"

// Session is what a rollback does to one conversation. The Python twin is an
// object with the same steps, each of them awaited except Taken and Run.
type Session interface {
	// Stop ends the reply in progress, if there is one. An error means that no
	// reply was touched, or that one was and may still write to the conversation.
	Stop() error
	// Interrupted reports whether Stop cut a reply off, also when it failed.
	Interrupted() bool
	// Taken reports whether a command such as /stop or /new has taken the
	// session over since Stop began. From then on the session belongs to the
	// command and the messages behind it, for good.
	Taken() bool
	// Load reads the conversation again.
	Load() ([]Row, error)
	// Settle records, in one write, that the removed messages need no answer any
	// more and that the edited one needs one again, or changes nothing. It comes
	// before the rewind: whatever a crash leaves behind, recovery then finds the
	// edited message unanswered and runs none of the removed ones.
	Settle(removed []string) error
	// Restore takes back what Settle recorded.
	Restore()
	// Drop records that the edited message needs no answer any more: a restart
	// must not run an edit that a command has ended.
	Drop()
	// Rewind removes the row and everything after it, or changes nothing.
	Rewind(rowID int64) error
	// Say posts one short message to the author.
	Say(text string)
	// Run starts the edited message as a new turn. Nothing may come between the
	// last look at Taken and this.
	Run()
	// Release lets waiting messages go on without the edit, as soon as a reply
	// that was cut off can no longer write to the conversation.
	Release()
}

// Rollback carries out a decision to roll back and reports whether the edited
// message ran. Every step that can fail comes before the edited text runs, so
// a failure never leaves it running on top of the old history. Whichever step
// fails, the author hears of it once and the session is released.
//
// A command can arrive during any step, so each is followed by a look at who
// owns the session. Once that is the command, the history is left as it is and
// the edited message never runs.
//
// running is the reply that is being stopped, nil for none: its messages may
// have been saved, or not, by the time it has stopped.
func Rollback(edit Edit, seen Snapshot, running *Running, turn string, session Session) bool {
	giveWay := func(rewound bool) bool {
		session.Drop()
		session.Say(TakenText(rewound))
		session.Release()
		return false
	}
	refuse := func(text func(stopped bool) string) bool {
		if session.Taken() {
			return giveWay(false)
		}
		session.Say(text(session.Interrupted()))
		session.Release()
		return false
	}
	if err := session.Stop(); err != nil || session.Taken() {
		return refuse(FailedText)
	}
	rows, err := session.Load()
	if err != nil {
		return refuse(FailedText)
	}
	decision := Decide(edit, rows, running)
	if session.Taken() || seen.Changed(rows, decision, turn) {
		return refuse(ChangedText)
	}
	if err := session.Settle(Removed(rows, decision.RowID, edit.MessageID)); err != nil {
		return refuse(FailedText)
	}
	if session.Taken() {
		session.Restore()
		return giveWay(false)
	}
	if decision.RowID != 0 {
		if err := session.Rewind(decision.RowID); err != nil {
			session.Restore()
			return refuse(FailedText)
		}
	}
	if session.Taken() {
		return giveWay(true)
	}
	session.Say(DoneText(decision.Tools))
	if session.Taken() {
		return giveWay(true)
	}
	session.Run()
	return true
}

// Texts the author sees.
const (
	ConfirmTitle = "Roll back to your edited message?"
	SaidStopped  = " The reply in progress was stopped."
)

// ConfirmText asks before removing later turns.
func ConfirmText(later int, tools bool) string {
	messages := "messages"
	if later == 1 {
		messages = "message"
	}
	text := fmt.Sprintf("This removes %d later %s and the replies from the conversation, then runs your edited message.", later, messages)
	if tools {
		text += " Actions already taken are not undone."
	}
	return text
}

// DoneText is posted once the history has been rewound. The old replies stay
// visible, so the note is what tells the author they no longer count.
func DoneText(tools bool) string {
	text := "Rolled back to your edited message."
	if tools {
		text += " Actions taken by the removed replies were not undone."
	}
	return text
}

var explanations = map[string]string{
	Compacted: "that message is now part of a summary",
	Merged:    "that message was handled together with others",
	Steered:   "that message was added to a reply already in progress",
	Elsewhere: "that message was handled by another session",
}

// ExplainText says why an edit was not applied.
func ExplainText(reason string) string {
	return "Your edit was not applied: " + explanations[reason] +
		", so the conversation cannot be rolled back to it. Nothing was changed."
}

// ChangedText refuses a rollback of a conversation that has moved on.
func ChangedText(stopped bool) string {
	text := "The conversation changed after your edit, so nothing was rolled back. Edit the message again to retry."
	if stopped {
		text += SaidStopped
	}
	return text
}

// FailedText reports a rollback that did not happen.
func FailedText(stopped bool) string {
	text := "The conversation could not be rolled back, so your edited message was not run."
	if stopped {
		text += SaidStopped
	}
	return text
}

// TakenText reports a rollback that a command such as /stop ended. An edit of a
// message that is no longer in the conversation does nothing, so the author has
// to send it again.
func TakenText(rewound bool) string {
	text := "A newer command took over, so your edited message was not run."
	if rewound {
		text += " The conversation was already rolled back, so send the message again if you still want it."
	}
	return text
}
