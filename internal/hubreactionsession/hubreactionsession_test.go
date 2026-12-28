package hubreactionsession

import (
	"encoding/json"
	"os"
	"path/filepath"
	"reflect"
	"testing"
)

// caseFile mirrors testdata/cases.json — the SAME bytes the Python contract
// test (tests/gateway/test_discord_hub_reaction_session.py) reads, so the
// twins cannot drift.
type caseFile struct {
	Constants struct {
		ProcessingEmoji               string `json:"processing_emoji"`
		MaxTrackedProcessingReactions int    `json:"max_tracked_processing_reactions"`
	} `json:"constants"`
	Cases []sharedCase `json:"cases"`
}

type sharedCase struct {
	Name          string    `json:"name"`
	Method        string    `json:"method"`
	MessageCached bool      `json:"message_cached"`
	ChannelID     string    `json:"channel_id"`
	MessageID     string    `json:"message_id"`
	SelfID        string    `json:"self_id"`
	MemberID      string    `json:"member_id"`
	Emoji         emojiSpec `json:"emoji"`
	Expect        struct {
		Proceed         bool     `json:"proceed"`
		Route           string   `json:"route"`
		Args            []string `json:"args"`
		Result          bool     `json:"result"`
		UsesLiveSession bool     `json:"uses_live_session"`
		Error           bool     `json:"error"`
	} `json:"expect"`
}

type emojiSpec struct {
	Kind  string     `json:"kind"`
	Raw   string     `json:"raw"`
	Name  string     `json:"name"`
	ID    string     `json:"id"`
	Inner *emojiSpec `json:"emoji"`
}

func loadCases(t *testing.T) caseFile {
	t.Helper()
	data, err := os.ReadFile(filepath.Join("testdata", "cases.json"))
	if err != nil {
		t.Fatalf("read shared case table: %v", err)
	}
	var table caseFile
	if err := json.Unmarshal(data, &table); err != nil {
		t.Fatalf("parse shared case table: %v", err)
	}
	if len(table.Cases) == 0 {
		t.Fatal("shared case table holds no cases")
	}
	return table
}

// buildEmoji decodes one shared-table emoji spec into the package's Emoji
// shape, mirroring _build_emoji in the Python contract test. The "invalid"
// kind maps to an unknown EmojiKind, which Decide must reject the way the
// library raises TypeError.
func buildEmoji(t *testing.T, spec emojiSpec) Emoji {
	t.Helper()
	e := Emoji{
		Kind: EmojiKind(spec.Kind),
		Raw:  spec.Raw,
		Name: spec.Name,
		ID:   spec.ID,
	}
	if spec.Inner != nil {
		inner := buildEmoji(t, *spec.Inner)
		e.Inner = &inner
	}
	return e
}

// TestSharedTableConstants pins the table's constants against the package's
// own — the same relationship the Python test asserts against hub.py.
func TestSharedTableConstants(t *testing.T) {
	table := loadCases(t)
	if table.Constants.ProcessingEmoji != ProcessingEmoji {
		t.Errorf("processing_emoji = %q, package constant = %q",
			table.Constants.ProcessingEmoji, ProcessingEmoji)
	}
	if table.Constants.MaxTrackedProcessingReactions != MaxTrackedProcessingReactions {
		t.Errorf("max_tracked_processing_reactions = %d, package constant = %d",
			table.Constants.MaxTrackedProcessingReactions, MaxTrackedProcessingReactions)
	}
}

// TestDecideMatchesSharedCaseTable runs every shared-table case through
// Decide and asserts the route, ordered arguments, result, and session
// binding the table names — the same assertions the Python contract test
// makes against the production _adapter_rpc path.
func TestDecideMatchesSharedCaseTable(t *testing.T) {
	for _, tc := range loadCases(t).Cases {
		t.Run(tc.Name, func(t *testing.T) {
			decision, err := Decide(Input{
				Method:        tc.Method,
				MessageCached: tc.MessageCached,
				ChannelID:     tc.ChannelID,
				MessageID:     tc.MessageID,
				SelfID:        tc.SelfID,
				MemberID:      tc.MemberID,
				Emoji:         buildEmoji(t, tc.Emoji),
			})
			if tc.Expect.Error {
				if err == nil {
					t.Fatalf("Decide succeeded, want error for invalid emoji shape")
				}
				return
			}
			if err != nil {
				t.Fatalf("Decide returned error: %v", err)
			}
			if decision.Proceed != tc.Expect.Proceed {
				t.Errorf("Proceed = %v, want %v", decision.Proceed, tc.Expect.Proceed)
			}
			if decision.Result != tc.Expect.Result {
				t.Errorf("Result = %v, want %v", decision.Result, tc.Expect.Result)
			}
			if !decision.Proceed {
				if decision.Route != "" || decision.Args != nil {
					t.Errorf("non-proceeding decision carries route %q args %v, want none",
						decision.Route, decision.Args)
				}
				return
			}
			if decision.Route != tc.Expect.Route {
				t.Errorf("Route = %q, want %q", decision.Route, tc.Expect.Route)
			}
			if !reflect.DeepEqual(decision.Args, tc.Expect.Args) {
				t.Errorf("Args = %v, want %v", decision.Args, tc.Expect.Args)
			}
			// The fix's invariant: the call binds the live session even though
			// the pre-fix binding would have used the cached message's (dead)
			// session.
			if !decision.UsesLiveSession {
				t.Errorf("UsesLiveSession = false, want the live-session invariant")
			}
			if decision.UsesLiveSession != tc.Expect.UsesLiveSession {
				t.Errorf("UsesLiveSession = %v, table names %v",
					decision.UsesLiveSession, tc.Expect.UsesLiveSession)
			}
			if decision.LegacyUsesCachedSession && !decision.UsesLiveSession {
				t.Errorf("decision reselected the legacy cached-session binding")
			}
		})
	}
}

// TestConvertEmoji is the direct mirror of discord.message.convert_emoji_reaction
// edge behaviour beyond the shared table: nested reactions, empty strings,
// and bracket-only strings.
func TestConvertEmoji(t *testing.T) {
	nested := Emoji{Kind: EmojiKindReaction, Inner: &Emoji{
		Kind: EmojiKindReaction, Inner: &Emoji{Kind: EmojiKindString, Raw: "👀"},
	}}
	if got, err := nested.Convert(); err != nil || got != "👀" {
		t.Errorf("nested reaction Convert = %q, %v; want 👀, nil", got, err)
	}
	if got, err := (Emoji{Kind: EmojiKindString, Raw: "<>"}).Convert(); err != nil || got != "" {
		t.Errorf("bracket-only string Convert = %q, %v; want empty, nil", got, err)
	}
	if got, err := (Emoji{Kind: EmojiKindString, Raw: "<<:party:123>>"}).Convert(); err != nil || got != ":party:123" {
		t.Errorf("double-wrapped string Convert = %q, %v; want :party:123, nil", got, err)
	}
	if _, err := (Emoji{Kind: EmojiKindReaction}).Convert(); err == nil {
		t.Error("reaction without inner emoji Convert succeeded, want error")
	}
	if _, err := (Emoji{Kind: "weird"}).Convert(); err == nil {
		t.Error("unknown kind Convert succeeded, want error")
	}
}

// TestDecideUnknownMethodFailsClosed pins the mirror of the hub branch's
// method gate: only add_reaction and remove_reaction reach the reaction path.
func TestDecideUnknownMethodFailsClosed(t *testing.T) {
	_, err := Decide(Input{
		Method:        "send_message",
		MessageCached: true,
		ChannelID:     "5511",
		MessageID:     "8822",
		SelfID:        "9001",
		MemberID:      "9001",
		Emoji:         Emoji{Kind: EmojiKindString, Raw: "👀"},
	})
	if err == nil {
		t.Fatal("Decide accepted an unknown method")
	}
}

// TestTrackerMirrorsProcessingReactionBookkeeping asserts the tracker's
// ordered-set semantics against the hub's bookkeeping rules: re-mark moves a
// key newest, removal drops it, and the cap evicts oldest-first.
func TestTrackerMirrorsProcessingReactionBookkeeping(t *testing.T) {
	tracker := NewTracker(3)

	tracker.Mark("a")
	tracker.Mark("b")
	tracker.Mark("c")
	if got := tracker.Keys(); !reflect.DeepEqual(got, []string{"a", "b", "c"}) {
		t.Fatalf("Keys = %v, want [a b c]", got)
	}

	// Re-marking an existing key moves it newest (pop then re-set).
	tracker.Mark("a")
	if got := tracker.Keys(); !reflect.DeepEqual(got, []string{"b", "c", "a"}) {
		t.Fatalf("after re-mark, Keys = %v, want [b c a]", got)
	}

	// The cap evicts oldest-first.
	tracker.Mark("d")
	if got := tracker.Keys(); !reflect.DeepEqual(got, []string{"c", "a", "d"}) {
		t.Fatalf("after eviction, Keys = %v, want [c a d]", got)
	}
	if tracker.Tracked("b") {
		t.Error("evicted key b still tracked")
	}

	// Unmark drops the key; absent keys are a no-op.
	tracker.Unmark("a")
	tracker.Unmark("missing")
	if got := tracker.Keys(); !reflect.DeepEqual(got, []string{"c", "d"}) {
		t.Fatalf("after unmark, Keys = %v, want [c d]", got)
	}
	if tracker.Len() != 2 {
		t.Fatalf("Len = %d, want 2", tracker.Len())
	}
}

// TestTrackerCapacityFloor pins the minimum-capacity guard.
func TestTrackerCapacityFloor(t *testing.T) {
	tracker := NewTracker(0)
	tracker.Mark("a")
	tracker.Mark("b")
	if got := tracker.Keys(); !reflect.DeepEqual(got, []string{"b"}) {
		t.Fatalf("Keys = %v, want [b] under floored capacity 1", got)
	}
}
