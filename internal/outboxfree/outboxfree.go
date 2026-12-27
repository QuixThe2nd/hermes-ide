// Package outboxfree decides when the provisioned home server outbox is a
// mention-free channel whose messages still open their own thread.
//
// The Discord adapter has two configured channel lists: free (no @mention
// needed, replies stay inline) and thread-free (channels of the free list that
// keep auto-threading). A channel in both needs no mention and gets one thread
// per message, which is what the outbox is for, so the default is to add the
// outbox to both. Explicit configuration wins over that default.
//
// Production Python never runs this module. Its twin is
// plugins/platforms/discord/outbox_free.py; both answer
// testdata/outbox_cases.json.
package outboxfree

import (
	"bytes"
	"encoding/json"
	"slices"
	"strings"
	"unicode/utf8"
)

// Wildcard in the free list makes every channel mention-free.
const Wildcard = "*"

// DefaultProfile owns a shared connection until a named profile claims it.
const DefaultProfile = "default"

// Sets holds the two channel lists; entries are IDs, names or Wildcard.
type Sets struct {
	Free       []string
	ThreadFree []string
}

// Origin is where a message came from and who wrote it.
type Origin struct {
	ChannelID string `json:"channel_id"`
	Bot       bool   `json:"bot"`
}

// Attach is a gateway asking to use a bot connection that a hub process, shared
// by several profiles, already holds.
type Attach struct {
	Owner    string `json:"owner"`    // profile the connection belongs to
	Incoming string `json:"incoming"` // profile that attaches
	Home     string `json:"home"`     // its home, "" when the gateway names none
}

// PinnedHome returns the home whose outbox a connection answers in after an
// attach, "" for none. current is the home pinned before it.
//
// The hub process has a home of its own, which is never the answer: a bot must
// not treat another profile's outbox as its own, even in the same server.
func PinnedHome(current string, attach Attach) string {
	sameOwner := attach.Owner == attach.Incoming
	if !sameOwner && attach.Owner != DefaultProfile {
		return current // One named profile cannot take over another's connection.
	}
	if sameOwner && attach.Home == "" {
		return current // An older gateway reconnecting does not change the owner.
	}
	return attach.Home
}

// RecordedOutbox returns the outbox channel ID in a home_server/state.json
// document, or "" when there is none. A damaged or oddly shaped document is
// "none", never an error: this runs for every incoming message.
//
// Only a string of ASCII digits is an ID. Configured lists also match channel
// names and Wildcard, so any other recorded text could exempt channels the
// home server does not own.
func RecordedOutbox(state []byte) string {
	if !utf8.Valid(state) {
		return ""
	}
	// Each level is decoded on its own so that an odd value elsewhere in the
	// document cannot hide a valid outbox.
	node := json.RawMessage(bytes.TrimPrefix(state, []byte("\ufeff")))
	for _, key := range []string{"channels", "chat", "outbox"} {
		var object map[string]json.RawMessage
		if json.Unmarshal(node, &object) != nil {
			return ""
		}
		node = object[key]
	}
	var id string
	if json.Unmarshal(node, &id) != nil || strings.Trim(id, "0123456789") != "" {
		return ""
	}
	return id
}

// Resolve returns the lists that apply to one message, or to the channel list
// as a whole when from is nil. The configured lists are never modified.
//
// The outbox is added only for a person writing directly in it:
//
//   - A thread below the outbox also matches configured lists through its parent
//     channel. The bot already follows threads it has joined; adding the outbox
//     there would make it answer in threads it is not part of.
//   - Another bot's message keeps needing a mention, or two bots sharing a
//     server could keep each other talking.
//
// A user who listed the outbox (or Wildcard) as free chose inline replies, so
// the lists stay exactly as configured.
func Resolve(outbox string, configured Sets, from *Origin) Sets {
	if outbox == "" || slices.Contains(configured.Free, Wildcard) || slices.Contains(configured.Free, outbox) {
		return configured
	}
	if from != nil && (from.Bot || from.ChannelID != outbox) {
		return configured
	}
	return Sets{
		Free:       with(configured.Free, outbox),
		ThreadFree: with(configured.ThreadFree, outbox),
	}
}

func with(list []string, id string) []string {
	if slices.Contains(list, id) {
		return list
	}
	return append(slices.Clone(list), id)
}
