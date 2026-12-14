package incidentwake

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// The shared table (testdata/cases.json) is the single decision corpus: Go
// asserts the strict expect shape (action, identity, redacted-message
// invariants) case by case, and the Python consumer contract test pipes the
// SAME requests through the built helper to assert parity — so every
// contract axis is covered once, here, and Python asserts only that it
// consults the helper faithfully.

type sharedCase struct {
	Name    string        `json:"name"`
	Request DecideRequest `json:"request"`
	Expect  struct {
		Action string `json:"action"`
	} `json:"expect"`
}

func loadSharedCases(t *testing.T) []sharedCase {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join("testdata", "cases.json"))
	if err != nil {
		t.Fatalf("read cases.json: %v", err)
	}
	var cases []sharedCase
	if err := json.Unmarshal(raw, &cases); err != nil {
		t.Fatalf("parse cases.json: %v", err)
	}
	if len(cases) == 0 {
		t.Fatal("cases.json is empty — the shared table must carry the corpus")
	}
	return cases
}

func TestSharedTableDecisions(t *testing.T) {
	seen := map[string]bool{}
	for _, tc := range loadSharedCases(t) {
		t.Run(tc.Name, func(t *testing.T) {
			resp := Decide(tc.Request)
			if resp.Action != tc.Expect.Action {
				t.Fatalf("action=%q want %q", resp.Action, tc.Expect.Action)
			}
			seen[resp.Action] = true
			switch resp.Action {
			case ActionWake, ActionSuppress:
				// A wake/suppress verdict must name the incident it decided
				// on; only drop may carry no identity.
				if resp.Identity == "" {
					t.Fatal("non-drop verdict without identity")
				}
				if want := IncidentIdentity(tc.Request.Platform, tc.Request.ErrorCode); resp.Identity != want {
					t.Fatalf("identity=%q want %q", resp.Identity, want)
				}
			case ActionDrop:
				if resp.Identity != "" {
					t.Fatalf("drop must not mint an identity, got %q", resp.Identity)
				}
			default:
				t.Fatalf("unknown action %q", resp.Action)
			}
			// Redaction is unconditional and bounded on every verdict.
			if len(resp.RedactedMessage) > MaxMessageLen {
				t.Fatalf("redacted message over bound: %d", len(resp.RedactedMessage))
			}
			for _, s := range tc.Request.ExtraSecrets {
				if strings.Contains(resp.RedactedMessage, s) {
					t.Fatalf("extra secret %q survived in %q", s, resp.RedactedMessage)
				}
			}
		})
	}
	// Relationship, not snapshot: the table must exercise every verdict kind.
	for _, action := range []string{ActionWake, ActionSuppress, ActionDrop} {
		if !seen[action] {
			t.Fatalf("shared table never produces action %q", action)
		}
	}
}

func TestSharedTableCredentialCasesNeverLeak(t *testing.T) {
	// No case may leak a credential shape into the redacted message,
	// regardless of which redaction pattern matches it.
	for _, tc := range loadSharedCases(t) {
		resp := Decide(tc.Request)
		for _, shape := range []string{"sk-live-", "xoxb-", "MTIzNDU2Nzg5MDEyMzQ1Njc4", "supersecretvalue99"} {
			if strings.Contains(resp.RedactedMessage, shape) {
				t.Fatalf("case %q leaked %q in %q", tc.Name, shape, resp.RedactedMessage)
			}
		}
	}
}

func TestRedactMessageScrubsCredentialShapes(t *testing.T) {
	cases := []struct {
		message string
		absent  string
	}{
		{"upstream rejected sk-live-ABC123def456 while refreshing", "sk-live-ABC123def456"},
		{"invalid auth: xoxb-123456789012-abcdefghijkl", "xoxb-123456789012"},
		{"login failed for api_key=supersecretvalue99", "supersecretvalue99"},
		{"401 Unauthorized (bearer abcdef1234567890)", "abcdef1234567890"},
		{"fingerprint " + strings.Repeat("a1", 40), strings.Repeat("a1", 40)},
	}
	for _, tc := range cases {
		out := RedactMessage(tc.message, nil)
		if strings.Contains(out, tc.absent) {
			t.Fatalf("secret survived: %q contains %q", out, tc.absent)
		}
		if !strings.Contains(out, redactedMarker) {
			t.Fatalf("expected redaction marker in %q", out)
		}
	}
}

func TestRedactMessageIsBounded(t *testing.T) {
	if out := RedactMessage(strings.Repeat("x", 10000), nil); len(out) > MaxMessageLen {
		t.Fatalf("message not bounded: %d", len(out))
	}
}

func TestRedactBeforeTruncate(t *testing.T) {
	// A secret that crosses the MaxMessageLen cut must still be scrubbed:
	// redaction runs before truncation.
	pad := strings.Repeat("x", MaxMessageLen-10)
	if out := RedactMessage(pad+" sk-live-ABC123def456", nil); strings.Contains(out, "ABC123def456") {
		t.Fatalf("secret tail survived the cut: %q", out)
	}
}

func TestIdentityTruncationStaysDistinct(t *testing.T) {
	// platform is capped at 64 and errorCode at 128 by normalize, so the
	// only way past MaxIdentityLen is a long platform + 128-char code —
	// platform | code = 192, one over the bound. The two incidents must
	// differ only in the tail the plain cut would discard, so the hash
	// suffix is the only thing keeping them distinct.
	platform := strings.Repeat("p", MaxPlatformLen)
	code := strings.Repeat("a", MaxErrorCodeLen)
	a := IncidentIdentity(platform, code)
	b := IncidentIdentity(platform, code[:MaxErrorCodeLen-1]+"y")
	if a == b {
		t.Fatal("truncated identities collided")
	}
	if len(a) > MaxIdentityLen {
		t.Fatalf("identity over bound: %d", len(a))
	}
}

// --- Journal semantics (the consumer's persist contract) -------------------
//
// The Python consumer persists a wake BEFORE delivering it and downgrades
// the wake to suppress when the write fails, so a broken journal can never
// become an every-failure wake loop. These tests pin the journal semantics
// that contract relies on, in the language that owns the journal format.

func TestLoadJournalSkipsTornLines(t *testing.T) {
	j, err := LoadJournal([]byte(
		`{"identity":"a|b","woke_at":10}` + "\n" +
			`{"identity":"a|b","woke_at":` + "\n" + // torn tail
			`not json` + "\n" +
			`{"identity":"","woke_at":5}` + "\n",
	))
	if err != nil {
		t.Fatalf("LoadJournal: %v", err)
	}
	if len(j.Entries) != 1 {
		t.Fatalf("entries=%d want 1", len(j.Entries))
	}
	if got := j.LastWokeAt("a|b"); got != 10 {
		t.Fatalf("LastWokeAt=%d want 10", got)
	}
}

func TestLoadJournalRefusesOversized(t *testing.T) {
	if _, err := LoadJournal(make([]byte, MaxJournalBytes+1)); err == nil {
		t.Fatal("oversized journal must be refused")
	}
}

func TestJournalRoundTripSuppressesImmediateRefire(t *testing.T) {
	// Persist a wake via AppendJournal, reload through LoadJournal (the exact
	// pair the consumer's journal file round-trips through), then re-decide:
	// the same incident inside the cooldown must suppress.
	req := DecideRequest{
		Platform: "discord", ErrorCode: "discord_token_lock",
		CooldownSeconds: 3600, Now: 1_000_000,
	}
	first := Decide(req)
	if first.Action != ActionWake {
		t.Fatalf("first decision: action=%q want wake", first.Action)
	}
	raw := AppendJournal(Journal{}, JournalEntry{Identity: first.Identity, WokeAt: req.Now})
	back, err := LoadJournal(raw)
	if err != nil {
		t.Fatalf("LoadJournal: %v", err)
	}
	req.Journal = back.Entries
	second := Decide(req)
	if second.Action != ActionSuppress || second.Reason != "cooldown" {
		t.Fatalf("refire after persisted wake: action=%q reason=%q", second.Action, second.Reason)
	}
}

func TestJournalFormatMatchesConsumerWriter(t *testing.T) {
	// The Python journal writer emits sorted-key JSON lines; LoadJournal must
	// accept exactly that shape, and AppendJournal must emit the same (the
	// two sides share one file format).
	line := `{"identity":"a|b","woke_at":42}`
	j, err := LoadJournal([]byte(line + "\n"))
	if err != nil {
		t.Fatalf("LoadJournal: %v", err)
	}
	if got := j.LastWokeAt("a|b"); got != 42 {
		t.Fatalf("LastWokeAt=%d want 42", got)
	}
	out := string(AppendJournal(Journal{}, JournalEntry{Identity: "a|b", WokeAt: 42}))
	if !strings.Contains(out, line) {
		t.Fatalf("AppendJournal line %q missing sorted-key shape %q", out, line)
	}
}

func TestJournalCorruptionNeverBlocksFutureWakes(t *testing.T) {
	// A journal with torn/garbage lines degrades to "no history": the next
	// failure still wakes rather than suppressing on phantom entries.
	j, err := LoadJournal([]byte("garbage\n{\"identity\":\n"))
	if err != nil {
		t.Fatalf("corrupt journal must not error: %v", err)
	}
	action, _ := JournalWake("discord|discord_token_lock", j, 1_000_000, 3600)
	if action != ActionWake {
		t.Fatalf("corrupt journal blocked a wake: action=%q", action)
	}
}

func TestDecideZeroNowFallsBackToWallClock(t *testing.T) {
	// The consumer may omit now; the helper must still make a deterministic
	// verdict for a journal entry far in the past (cooldown expired against
	// wall clock).
	resp := Decide(DecideRequest{
		Platform: "discord", ErrorCode: "x", CooldownSeconds: 1,
		Journal: []JournalEntry{{Identity: "discord|x", WokeAt: 1}},
	})
	if resp.Action != ActionWake {
		t.Fatalf("stale journal entry with wall-clock now: action=%q want wake", resp.Action)
	}
}
