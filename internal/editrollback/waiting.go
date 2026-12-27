package editrollback

// Waiting is an event queued behind the reply in progress. It may hold several
// messages, because messages that arrive close together are joined.
type Waiting struct {
	Parts       []Part
	Text        string
	Author      string
	Attachments []string
}

// Results of applying an edit to a waiting event.
const (
	NotWaiting  = "not waiting" // look for the message in the conversation
	Settled     = "settled"     // the edit needs nothing more
	Inseparable = "inseparable" // the old text cannot be found with certainty
)

// Replace swaps an edited message's text where it waits, so the message runs
// once, in its place, with the new text. Attachments follow the edit only when
// the event is that message alone: in a joined event nothing says which
// message an attachment came with, and dropping another message's file would
// lose it.
func (w *Waiting) Replace(edit Edit, attachments []string) string {
	held := -1
	for i, part := range w.Parts {
		if part.MessageID == edit.MessageID {
			held = i
			break
		}
	}
	if held < 0 {
		return NotWaiting
	}
	alone := len(w.Parts) == 1
	if w.Parts[held].Digest == edit.Digest || (alone && !sameAuthor(w.Author, edit.Author)) {
		return Settled
	}
	edited := Part{MessageID: edit.MessageID, Digest: edit.Digest, Text: edit.Text}
	parts, text, ok := ReplacePart(w.Parts, w.Text, edited)
	if !ok {
		return Inseparable
	}
	w.Parts, w.Text = parts, text
	if alone {
		w.Attachments = attachments
	}
	return Settled
}
