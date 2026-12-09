// Package hubreactionsession is the Go twin of the Discord hub reaction-RPC
// session contract in plugins/platforms/discord/hub.py (the reaction branch of
// DiscordHubServer._adapter_rpc): which discord.HTTPClient route a reaction
// RPC resolves to, the ordered arguments that route receives, and which
// session the call is bound to.
//
// This is the canonical statement of the contract; the Python module is what
// the runtime executes (deployments — pip, docker — carry no Go toolchain,
// the same arrangement as every other internal/* twin). The shared case
// table (testdata/cases.json) is asserted from BOTH sides: the Go tests here
// and the Python contract test
// (tests/gateway/test_discord_hub_reaction_session.py) read the same bytes,
// so the twins cannot drift.
//
// Contract (shared with the Python twin):
//
//   - A reaction RPC whose message is absent from the hub's _raw_messages
//     cache resolves to nothing and returns False. No route is selected and
//     no HTTP call is issued.
//   - Otherwise the call is issued against the adapter's CURRENT client
//     session (adapter._client._connection.http), never against
//     message._state.http. The cached message binds the session of the
//     client that RECEIVED it; after the hub evicts a fatally-failed adapter
//     and reconnects a fresh commands.Bot, that session is closed and any
//     call bound to it dies with RuntimeError('Session is closed') (the
//     9 Dec 2026 production failures this contract exists to prevent).
//     LegacyUsesCachedSession records that the pre-fix binding would have
//     used that stale session; UsesLiveSession is the post-fix invariant.
//   - The emoji argument is converted exactly as
//     discord.message.convert_emoji_reaction (discord.py 2.7.1) does:
//     Reaction unwraps to its inner emoji, Emoji renders "name:id",
//     PartialEmoji renders "name:id" when custom (id present) and bare
//     "name" otherwise, and a string has its angle brackets stripped.
//     Anything else is an error (TypeError in Python).
//   - add_reaction routes to HTTPClient.add_reaction(channel_id, message_id,
//     emoji).
//   - remove_reaction routes to HTTPClient.remove_own_reaction(channel_id,
//     message_id, emoji) when the member is the client's own user (the
//     library's member.id == state.self_id comparison), else to
//     HTTPClient.remove_reaction(channel_id, message_id, emoji, member_id).
//   - The processing-reaction bookkeeping (Tracker) mirrors the hub's
//     👀 tracking: an added processing reaction re-marks its key newest and
//     evicts oldest-first past the cap; a removed processing reaction drops
//     its key.
package hubreactionsession

import (
	"fmt"
	"strings"
)

// HTTP routes a reaction RPC can resolve to — the discord.HTTPClient method
// names of discord.py 2.7.1, mirrored from discord.Message.add_reaction and
// discord.Message.remove_reaction.
const (
	RouteAddReaction       = "add_reaction"
	RouteRemoveOwnReaction = "remove_own_reaction"
	RouteRemoveReaction    = "remove_reaction"
)

// Method names accepted by the reaction branch of _adapter_rpc.
const (
	MethodAddReaction    = "add_reaction"
	MethodRemoveReaction = "remove_reaction"
)

// ProcessingEmoji mirrors _PROCESSING_REACTION_EMOJI in hub.py: the 👀 the
// hub sets on inbound notices while a generation works on them. The shared
// table pins it against the Python constant.
const ProcessingEmoji = "👀"

// MaxTrackedProcessingReactions mirrors _MAX_TRACKED_PROCESSING_REACTIONS in
// hub.py: the oldest-first eviction cap on the per-client processing-reaction
// bookkeeping. The shared table pins it against the Python constant.
const MaxTrackedProcessingReactions = 4096

// EmojiKind names the accepted shapes of the emoji RPC parameter, mirroring
// the type ladder of discord.message.convert_emoji_reaction.
type EmojiKind string

const (
	EmojiKindString   EmojiKind = "string"
	EmojiKindEmoji    EmojiKind = "emoji"
	EmojiKindPartial  EmojiKind = "partial_emoji"
	EmojiKindReaction EmojiKind = "reaction"
)

// Emoji is the Go mirror of the emoji shapes convert_emoji_reaction accepts.
// Kind selects which fields are read:
//
//   - string: Raw (unicode emoji or "<:name:id>"/":name:id" form)
//   - emoji: Name and ID (a full guild Emoji)
//   - partial_emoji: Name, and ID when the emoji is custom
//   - reaction: Inner (the emoji the Reaction carries)
type Emoji struct {
	Kind  EmojiKind
	Raw   string
	Name  string
	ID    string
	Inner *Emoji
}

// Convert renders the emoji to the reaction-string form discord's HTTP layer
// expects, mirroring discord.message.convert_emoji_reaction (discord.py
// 2.7.1) branch-for-branch:
//
//   - Reaction: the inner emoji, converted recursively.
//   - Emoji: "name:id".
//   - PartialEmoji: "name:id" when custom (id present), else bare "name"
//     (PartialEmoji._as_reaction).
//   - string: stripped of angle brackets — Reactions arrive as ":name:id"
//     or "<name:id>", and no existing emoji has <> in it, so the library
//     strips both corners. Python's str.strip('<>') removes any leading and
//     trailing characters in {'<', '>'}; strings.Trim with the same cutset
//     is its exact analogue.
//
// Any other kind is an error — the analogue of the library's TypeError.
func (e Emoji) Convert() (string, error) {
	switch e.Kind {
	case EmojiKindReaction:
		if e.Inner == nil {
			return "", fmt.Errorf("hubreactionsession: reaction emoji carries no inner emoji")
		}
		return e.Inner.Convert()
	case EmojiKindEmoji:
		return e.Name + ":" + e.ID, nil
	case EmojiKindPartial:
		if e.ID != "" {
			return e.Name + ":" + e.ID, nil
		}
		return e.Name, nil
	case EmojiKindString:
		return strings.Trim(e.Raw, "<>"), nil
	default:
		return "", fmt.Errorf("hubreactionsession: emoji argument must be str, Emoji, or Reaction, not %q", e.Kind)
	}
}

// Input carries every value the reaction branch of _adapter_rpc needs to
// select a route. IDs travel as strings: Discord snowflakes are opaque here
// and the shared JSON table avoids 64-bit float hazards by keeping them
// textual end to end.
type Input struct {
	// Method is MethodAddReaction or MethodRemoveReaction.
	Method string
	// MessageCached reports whether the hub's _raw_messages cache holds the
	// target message. When false, the RPC resolves to False with no HTTP call.
	MessageCached bool
	// ChannelID and MessageID come from the cached message (message.channel.id,
	// message.id) — the library's own argument sources.
	ChannelID string
	MessageID string
	// SelfID is the live client's connection-state self_id.
	SelfID string
	// MemberID is the member the removal is issued for (adapter._client.user
	// in the hub's remove branch).
	MemberID string
	// Emoji is the RPC's emoji parameter in any accepted shape.
	Emoji Emoji
}

// Decision is the resolved outcome of one reaction RPC.
type Decision struct {
	// Proceed reports whether an HTTP call is issued at all. False only when
	// the cached message is absent (the RPC then returns False to the caller).
	Proceed bool
	// Route is one of RouteAddReaction, RouteRemoveOwnReaction or
	// RouteRemoveReaction — the discord.HTTPClient method to call.
	Route string
	// Args are the ordered positional arguments for Route, matching the
	// library's call exactly.
	Args []string
	// Result is what _adapter_rpc returns to the RPC caller: True when the
	// call was issued (the http route returns None), False when it was not.
	Result bool
	// UsesLiveSession is the post-fix invariant: the call is bound to the
	// adapter's CURRENT client session, never the cached message's state.
	UsesLiveSession bool
	// LegacyUsesCachedSession records what the pre-fix code did: the call was
	// bound to message._state.http, the session of the client that received
	// the message — dead after a reconnect. It is the bug descriptor, kept so
	// tests can assert the fixed decision can never reselect it.
	LegacyUsesCachedSession bool
}

// Decide selects the route, ordered arguments, return value, and session
// binding for one reaction RPC. It mirrors the reaction branch of
// DiscordHubServer._adapter_rpc in plugins/platforms/discord/hub.py,
// including the library's own branch shapes from discord.Message (discord.py
// 2.7.1):
//
//   - message absent from the cache -> no call, Result False.
//   - emoji conversion happens before any route choice and fails closed on
//     unknown shapes.
//   - remove_reaction compares MemberID to SelfID exactly as the library
//     compares member.id to state.self_id: equality selects
//     remove_own_reaction, anything else selects remove_reaction with the
//     member appended.
func Decide(in Input) (Decision, error) {
	if !in.MessageCached {
		return Decision{Proceed: false, Result: false}, nil
	}
	converted, err := in.Emoji.Convert()
	if err != nil {
		return Decision{}, err
	}
	args := []string{in.ChannelID, in.MessageID, converted}
	var route string
	switch in.Method {
	case MethodAddReaction:
		route = RouteAddReaction
	case MethodRemoveReaction:
		if in.MemberID == in.SelfID {
			route = RouteRemoveOwnReaction
		} else {
			route = RouteRemoveReaction
			args = append(args, in.MemberID)
		}
	default:
		return Decision{}, fmt.Errorf("hubreactionsession: unknown reaction method %q", in.Method)
	}
	return Decision{
		Proceed:                 true,
		Route:                   route,
		Args:                    args,
		Result:                  true,
		UsesLiveSession:         true,
		LegacyUsesCachedSession: true,
	}, nil
}

// Tracker mirrors the hub's per-client processing-reaction bookkeeping
// (client.processing_reactions in hub.py): an insertion-ordered set capped
// at MaxTrackedProcessingReactions, evicting oldest-first. The Python side is
// an OrderedDict used as an ordered set; the tracker keeps the same semantics
// for the twin contract:
//
//   - Mark re-marks an already-tracked key newest (Python pops then re-sets),
//     then evicts oldest-first while over capacity.
//   - Unmark drops the key when present (Python's pop(raw_key, None)).
type Tracker struct {
	order []string
	set   map[string]struct{}
	max   int
}

// NewTracker returns a Tracker evicting oldest-first past capacity. A
// capacity below 1 is lifted to 1 — a tracker that can hold nothing is not a
// usable mirror of the hub's bookkeeping.
func NewTracker(capacity int) *Tracker {
	if capacity < 1 {
		capacity = 1
	}
	return &Tracker{set: make(map[string]struct{}), max: capacity}
}

// Mark records key as the newest tracked reaction, evicting oldest-first
// while the tracker exceeds its capacity. Mirrors the add_reaction branch:
// pop, re-set, then popitem(last=False) until under the cap.
func (t *Tracker) Mark(key string) {
	t.Unmark(key)
	t.order = append(t.order, key)
	t.set[key] = struct{}{}
	for len(t.order) > t.max {
		oldest := t.order[0]
		t.order = t.order[1:]
		delete(t.set, oldest)
	}
}

// Unmark drops key when tracked; absent keys are a no-op, mirroring the
// remove_reaction branch's pop(raw_key, None).
func (t *Tracker) Unmark(key string) {
	if _, ok := t.set[key]; !ok {
		return
	}
	delete(t.set, key)
	for i, existing := range t.order {
		if existing == key {
			t.order = append(t.order[:i], t.order[i+1:]...)
			return
		}
	}
}

// Tracked reports whether key is currently tracked.
func (t *Tracker) Tracked(key string) bool {
	_, ok := t.set[key]
	return ok
}

// Len reports the number of tracked keys.
func (t *Tracker) Len() int {
	return len(t.order)
}

// Keys returns the tracked keys oldest-first, matching the iteration order
// of the Python OrderedDict the reap path walks.
func (t *Tracker) Keys() []string {
	out := make([]string, len(t.order))
	copy(out, t.order)
	return out
}
