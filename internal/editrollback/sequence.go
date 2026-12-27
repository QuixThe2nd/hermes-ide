package editrollback

import "fmt"

// Session is what a rollback does to one conversation. The Python twin is an
// object with the same steps, each of them awaited.
type Session interface {
	// Stop ends the reply in progress and reports whether it can no longer
	// write to the conversation. It is called when nothing is running too.
	Stop() bool
	// Load reads the conversation again.
	Load() ([]Row, error)
	// Rewind removes the row and everything after it, or changes nothing.
	Rewind(rowID int64) error
	// Say posts one short message to the author.
	Say(text string)
	// Run starts the edited message as a new turn.
	Run()
	// Release lets waiting messages go on without the edit.
	Release()
}

// Rollback carries out a decision to roll back and reports whether the edited
// message ran. Every step that can fail comes before the edited text runs, so
// a failure never leaves it running on top of the old history.
//
// running is the reply that is being stopped, nil for none: its messages may
// have been saved, or not, by the time it has stopped.
func Rollback(edit Edit, seen Snapshot, running *Running, turn string, session Session) bool {
	stopped := running != nil
	refuse := func(text string) bool {
		session.Say(text)
		session.Release()
		return false
	}
	if !session.Stop() {
		return refuse(FailedText(false))
	}
	rows, err := session.Load()
	if err != nil {
		return refuse(FailedText(stopped))
	}
	decision := Decide(edit, rows, running)
	if seen.Changed(rows, decision, turn) {
		return refuse(ChangedText(stopped))
	}
	if decision.RowID != 0 {
		if err := session.Rewind(decision.RowID); err != nil {
			return refuse(FailedText(stopped))
		}
	}
	session.Say(DoneText(decision.Tools))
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
