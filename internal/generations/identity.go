package generations

import (
	"slices"
	"strings"
)

// Event identity: which delivery a receipt, a handback or a repeated offer
// speaks about.
//
// Every internal turn is anchored to the user message it answers, so all
// background completions of a chat carry the message id of the same user
// message. Identified by that id, a receipt for one result dropped the
// retained copy of another. A completion therefore goes by its own name.
//
// The Python twins are event_identity and completion_offer in
// gateway/generations_receipts.py. Both replay testdata/identity-cases.json.

// Kinds of identity, named after the event field that holds the value.
const (
	KindCompletion = "ledger_message_id"
	KindMessage    = "message_id"
	KindText       = "text"
)

// completionPrefix starts the name of a background completion. Other events
// use the same field for the platform message that their answer replies to.
const completionPrefix = "watch:"

// Event is the part of a routed event that names it.
type Event struct {
	// Completion is the name of the background completion, "" for others.
	Completion string `json:"ledger_message_id,omitempty"`
	// MessageID is the platform message, or the one a completion answers.
	MessageID string `json:"message_id,omitempty"`
	Text      string `json:"text,omitempty"`
	// MediaURLs are the attachments of the event.
	MediaURLs []string `json:"media_urls,omitempty"`
}

// IsCompletion: the event reports a background completion.
func (e Event) IsCompletion() bool {
	return strings.HasPrefix(e.Completion, completionPrefix)
}

// Identity names the event as every client serializes it. An event without
// any id falls back to its text, which identical messages share: such an
// identity never proves which of them came back.
func (e Event) Identity() (kind, value string) {
	switch {
	case e.IsCompletion():
		return KindCompletion, e.Completion
	case e.MessageID != "":
		return KindMessage, e.MessageID
	default:
		return KindText, e.Text
	}
}

// RepeatsOffer reports whether later offers what e already offered for the
// same session. Only completions repeat: a user message reaches the hub once,
// from the platform. The content counts too, because a queued completion can
// absorb a user message. Its name stays the same, and the copy the hub holds
// lacks the user's words, so the event is routed: a result told twice is
// better than a message that is lost.
func (e Event) RepeatsOffer(later Event) bool {
	return e.IsCompletion() && e.Completion == later.Completion &&
		e.Text == later.Text && slices.Equal(e.MediaURLs, later.MediaURLs)
}
