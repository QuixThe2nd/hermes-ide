// Package editrollback is the Go twin of the edit-to-rollback contract in
// gateway/edit_rollback.py: what the gateway does when the author of a message
// edits it after Hermes has already taken it.
//
// This is the canonical statement of the contract; the Python module is what
// the runtime executes (deployments carry no Go toolchain, the same
// arrangement as every other internal/* twin). The shared case table
// (testdata/cases.json) is asserted from BOTH sides: the Go tests here and
// tests/gateway/test_edit_rollback_contract.py read the same bytes, so the
// twins cannot drift.
//
// Contract (shared with the Python twin):
//
//   - An edit is identified by its message id and edit time. A platform sends
//     the same update again when a link preview loads, so an update with no
//     edit time, no text, a bot author or unchanged text is not an edit.
//   - Only the author's own edit of a message the conversation holds counts.
//     Anything else is ignored without a reply.
//   - With no later user turn the rollback happens at once. With later turns
//     nothing changes until the author confirms, and the prompt says how many
//     turns go.
//   - A message that shares its place in the conversation with other text
//     (merged with others, folded into a summary, or added to a running reply)
//     cannot be removed by itself, so the history stays as it is and the
//     author is told why.
//   - A confirmed rollback goes ahead only on the conversation the author was
//     asked about. Rows added since are allowed only when the reply that was
//     running at that time, and has just been stopped, wrote them.
//   - The edited text runs only after the rewind has succeeded (Rollback in
//     sequence.go).
package editrollback

import (
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"strconv"
	"strings"
)

// Hub frame types. An edit travels under its own type because a gateway from
// before this contract ignores unknown types; as an ordinary event it would
// run the edited text on top of the old history.
const (
	FrameEvent = "event"
	FrameEdit  = "edit"
)

// Kinds of event identity the hub matches a returned delivery by.
const (
	IdentityEdit    = "edit_id"
	IdentityMessage = "message_id"
	IdentityText    = "text"
)

// Actions Decide can choose.
const (
	Ignore   = "ignore"   // say nothing, change nothing
	Explain  = "explain"  // change nothing and say why
	Confirm  = "confirm"  // change nothing until the author agrees
	RollBack = "rollback" // act now
)

// Reasons an edit is explained instead of applied.
const (
	Compacted = "compacted"
	Merged    = "merged"
	Steered   = "steered"
	Elsewhere = "elsewhere" // chosen by the gateway, which alone sees the other sessions
)

// digestLength is the number of hex characters kept of a text digest.
const digestLength = 16

// Digest fingerprints message text without storing it a second time.
func Digest(text string) string {
	sum := sha256.Sum256([]byte(strings.TrimSpace(text)))
	return hex.EncodeToString(sum[:])[:digestLength]
}

// PlainText is message text as the author wrote it, minus mentions of the bot
// itself: adding or removing the ping does not change what was asked.
func PlainText(text, botID string) string {
	if botID != "" {
		text = strings.ReplaceAll(text, "<@"+botID+">", "")
		text = strings.ReplaceAll(text, "<@!"+botID+">", "")
	}
	return strings.TrimSpace(text)
}

// EditID names one edit of one message.
func EditID(messageID string, editedMicros int64) string {
	return fmt.Sprintf("%s:%d", messageID, editedMicros)
}

// editTime reads the edit time out of an EditID; anything malformed is older
// than every real edit.
func editTime(editID string) int64 {
	_, micros, _ := strings.Cut(editID, ":")
	value, err := strconv.ParseInt(micros, 10, 64)
	if err != nil {
		return 0
	}
	return value
}

// Newer reports whether editID was made after seen. An equal id is the same
// edit delivered again.
func Newer(editID, seen string) bool {
	return editTime(editID) > editTime(seen)
}

// RawEdit is what the platform says about an updated message. Cached is the
// text the client still remembers from before the update, when it has any.
type RawEdit struct {
	MessageID    string
	FromBot      bool
	EditedMicros int64
	HasText      bool
	Text         string
	HasCached    bool
	Cached       string
	BotID        string
}

// Admit returns the edit's id, or "" when the update is not an author's edit.
// A message missing from the client's cache is still admitted: the gateway
// compares its text with the conversation.
func (r RawEdit) Admit() string {
	if r.FromBot || !r.HasText || r.EditedMicros == 0 {
		return ""
	}
	if r.HasCached && PlainText(r.Cached, r.BotID) == PlainText(r.Text, r.BotID) {
		return ""
	}
	return EditID(r.MessageID, r.EditedMicros)
}

// FrameType is the hub frame an event travels in. Once the history has been
// rewound the edited message is an ordinary message.
func FrameType(editID string, applied bool) string {
	if editID != "" && !applied {
		return FrameEdit
	}
	return FrameEvent
}

// EventIdentity is what the hub recognises a returned event by. The edit id
// comes first: an edit carries the message id of the original delivery, and
// two edits of one message are two events.
func EventIdentity(editID, messageID, text string) (kind, value string) {
	switch {
	case editID != "":
		return IdentityEdit, editID
	case messageID != "":
		return IdentityMessage, messageID
	default:
		return IdentityText, text
	}
}

// Part is one platform message inside an event. Text stays empty until a
// second message joins, because until then it is the event's own text.
type Part struct {
	MessageID string
	Digest    string
	Text      string
}

// MergeParts records which messages an event consists of when a second event's
// text is about to be joined to it. A side that does not know its messages is
// kept as an unnamed part, so a merged event never looks like a single one.
func MergeParts(parts []Part, text string, incoming []Part, incomingText string) []Part {
	if len(parts) == 0 && len(incoming) == 0 {
		return nil
	}
	return append(filled(parts, text), filled(incoming, incomingText)...)
}

func filled(parts []Part, text string) []Part {
	switch len(parts) {
	case 0:
		return []Part{{Text: text}}
	case 1:
		return []Part{{MessageID: parts[0].MessageID, Digest: parts[0].Digest, Text: text}}
	default:
		return append([]Part(nil), parts...)
	}
}

// joined is the text the gateway makes out of parts.
func joined(parts []Part) string {
	var texts []string
	for _, part := range parts {
		if part.Text != "" {
			texts = append(texts, part.Text)
		}
	}
	return strings.Join(texts, "\n")
}

// ReplacePart puts edited text in place of one message of an event that has
// not run yet. ok is false when the event's text is not simply its parts put
// together, because then the old text cannot be found with certainty.
func ReplacePart(parts []Part, text string, edited Part) (replaced []Part, newText string, ok bool) {
	if len(parts) == 1 && parts[0].MessageID == edited.MessageID {
		return []Part{{MessageID: edited.MessageID, Digest: edited.Digest}}, edited.Text, true
	}
	if joined(parts) != text {
		return nil, "", false
	}
	replaced = append([]Part(nil), parts...)
	for i := range replaced {
		if replaced[i].MessageID == edited.MessageID {
			replaced[i] = edited
			ok = true
		}
	}
	if !ok {
		return nil, "", false
	}
	return replaced, joined(replaced), true
}

// Edit is one author's edit as the gateway receives it.
type Edit struct {
	MessageID string
	Author    string
	Digest    string // of the new text as written
	Text      string // as the conversation would store it
	// Unanswered is set when recovery brings the edit back because the ledger
	// still counts the message as unanswered (see Ledger).
	Unanswered bool
}

// Row is one stored message, oldest first. Active rows are what the model sees;
// a row that is not active was folded into a summary. Rows an earlier rewind
// removed are not part of the conversation and are never passed in.
type Row struct {
	ID        int64
	Active    bool
	Turn      bool              // a message a person sent
	MessageID string            // the platform message it was saved for
	Parts     map[string]string // every platform message in it, with its digest
	Steered   map[string]string // messages added to a running reply, with digests
	Author    string
	Text      string
	Tools     bool
}

// Running is the reply in progress. Its messages may not be saved yet.
type Running struct {
	MessageID string
	Parts     map[string]string
	Steered   map[string]string
	Author    string
	Tools     bool
}

// summarised reports whether an archived row is this reply's own message, which
// means the reply was long enough to fold it into a summary. The archived copy
// of a turn that /retry or an earlier edit ran again says nothing about it.
func (r *Running) summarised(archived Row, messageID string) bool {
	return archived.MessageID == r.MessageID && archived.Parts[messageID] == r.Parts[messageID]
}

// Decision is what to do about an edit. RowID is 0 when the message is running
// but not saved, so there is nothing to rewind once the reply has stopped.
type Decision struct {
	Action string
	Reason string
	RowID  int64
	Later  int
	Tools  bool
}

// Decide chooses what to do about an edit from the conversation as it is now.
func Decide(edit Edit, rows []Row, running *Running) Decision {
	decision := decide(edit, rows, running)
	// What a summary replaced may be a copy the rollback itself has passed over.
	if edit.Unanswered && (decision.Action == Ignore || decision.Reason == Compacted) {
		return unanswered(edit, rows, running)
	}
	return decision
}

func decide(edit Edit, rows []Row, running *Running) Decision {
	if running != nil {
		if digest, held := running.Parts[edit.MessageID]; held {
			if !sameAuthor(running.Author, edit.Author) || digest == edit.Digest {
				return Decision{Action: Ignore}
			}
			target := newestTurn(edit, rows, true)
			if old := newestTurn(edit, rows, false); target < 0 && old >= 0 && running.summarised(rows[old], edit.MessageID) {
				return Decision{Action: Explain, Reason: Compacted}
			}
			if len(running.Parts) > 1 {
				return Decision{Action: Explain, Reason: Merged}
			}
			return act(edit, rows, target, running)
		}
		if digest, held := running.Steered[edit.MessageID]; held {
			return explain(Steered, digest == edit.Digest)
		}
	}
	// The newest copy counts: a message that ran again has an older, removed or
	// summarised copy. What the model still sees comes before what it does not.
	for _, active := range []bool{true, false} {
		for i := len(rows) - 1; i >= 0; i-- {
			row := rows[i]
			if row.Active != active {
				continue
			}
			// A row /retry made out of a steered message holds it on its own.
			if !row.holds(edit.MessageID) {
				if digest, held := row.Steered[edit.MessageID]; held {
					return explain(Steered, digest == edit.Digest)
				}
				continue
			}
			if !sameAuthor(row.Author, edit.Author) || row.unchanged(edit) {
				return Decision{Action: Ignore}
			}
			if !row.Active {
				return Decision{Action: Explain, Reason: Compacted}
			}
			if len(row.Parts) > 1 {
				return Decision{Action: Explain, Reason: Merged}
			}
			return act(edit, rows, i, running)
		}
	}
	return Decision{Action: Ignore}
}

func explain(reason string, unchanged bool) Decision {
	if unchanged {
		return Decision{Action: Ignore}
	}
	return Decision{Action: Explain, Reason: reason}
}

// sameAuthor accepts a message saved without its author: platforms let nobody
// but the author edit a message.
func sameAuthor(stored, editor string) bool {
	return stored == "" || stored == editor
}

// holds reports whether the row was saved for the message. A notice may borrow a
// message id to reply to, but only a person's text names the messages in it.
func (r Row) holds(messageID string) bool {
	_, part := r.Parts[messageID]
	return part || r.Turn && r.MessageID == messageID
}

// unchanged compares digests, or stored text for a row saved without one.
func (r Row) unchanged(edit Edit) bool {
	if digest := r.Parts[edit.MessageID]; digest != "" {
		return digest == edit.Digest
	}
	return r.Text == edit.Text
}

// newestTurn finds the newest active or summarised row of a message, or -1.
func newestTurn(edit Edit, rows []Row, active bool) int {
	for i := len(rows) - 1; i >= 0; i-- {
		if rows[i].Active == active && rows[i].holds(edit.MessageID) {
			return i
		}
	}
	return -1
}

// unsaved reports whether the reply answers a message that is not among the
// saved ones yet. A message /retry sends again is known by its parts alone.
func (r *Running) unsaved(saved map[string]bool) bool {
	if len(r.Parts) == 0 {
		return r.MessageID != "" && !saved[r.MessageID]
	}
	named := false
	for id := range r.Parts {
		if id != "" && saved[id] {
			return false
		}
		named = named || id != ""
	}
	return named
}

func act(edit Edit, rows []Row, target int, running *Running) Decision {
	decision := Decision{Action: RollBack}
	saved := map[string]bool{edit.MessageID: true}
	for i, row := range rows {
		if !row.Active {
			continue
		}
		saved[row.MessageID] = true
		for _, ids := range []map[string]string{row.Parts, row.Steered} {
			for id := range ids {
				saved[id] = true
			}
		}
		if target < 0 || i < target {
			continue
		}
		decision.Tools = decision.Tools || row.Tools
		if i > target && (row.Turn || len(row.Steered) > 0) {
			decision.Later++
		}
	}
	if target >= 0 {
		decision.RowID = rows[target].ID
	}
	if running != nil {
		decision.Tools = decision.Tools || running.Tools
		if running.unsaved(saved) {
			decision.Later++
		}
		for id := range running.Steered {
			if !saved[id] {
				decision.Later++
			}
		}
	}
	if decision.Later > 0 {
		decision.Action = Confirm
	}
	return decision
}

// Snapshot is the conversation an edit was decided on. Turn names the reply
// that was running then, "" for none.
type Snapshot struct {
	Rows  []Stamp
	Later int
	Turn  string
}

// Stamp identifies one active row and what it said.
type Stamp struct {
	ID     int64
	Digest string
}

// Take records the conversation a decision was made on.
func Take(rows []Row, decision Decision, turn string) Snapshot {
	return Snapshot{Rows: stamps(rows), Later: decision.Later, Turn: turn}
}

func stamps(rows []Row) []Stamp {
	var active []Stamp
	for _, row := range rows {
		if row.Active {
			active = append(active, Stamp{ID: row.ID, Digest: Digest(row.Text)})
		}
	}
	return active
}

// Changed reports whether the conversation is no longer the one the edit was
// decided on. turn names the reply running now, or the one just stopped.
func (s Snapshot) Changed(rows []Row, decision Decision, turn string) bool {
	if decision.Action != Confirm && decision.Action != RollBack {
		return true
	}
	if decision.Later != s.Later || (turn != "" && turn != s.Turn) {
		return true
	}
	now := stamps(rows)
	if len(now) < len(s.Rows) {
		return true
	}
	for i, stamp := range s.Rows {
		if now[i] != stamp {
			return true
		}
	}
	// Rows were added. Only the reply that was already running may have done
	// that, and the edited message has to be among them if it was not saved.
	return len(now) > len(s.Rows) && (turn == "" || decision.RowID == 0)
}
