package incidentwake

// Decision-layer contract tests, expressed natively in Go so the behaviour
// the Python adapter layer relies on is pinned where it is owned. Each test
// here mirrors a contract the gateway fire-site and the inbox_sparks
// consumer/drain depend on; expressing them in Go (rather than re-asserting
// them through Python mocks) is what lets the Python side stay a thin,
// enqueue-only adapter. All tests run under plain `go test` with no external
// services.

import (
	"strings"
	"testing"
)

// --- Decision table (moved from the Python consumer contract) ---------------
//
// These are the decision-layer contracts the Python consumer previously
// asserted through a mocked helper; they belong to the owner of the logic, so
// they live here as real `go test` coverage. The Python side keeps only the
// seams it genuinely owns (enqueue, subprocess bridge, routing, drain).

func TestDecisionAxes(t *testing.T) {
	const now = 1_000_000
	entry := JournalEntry{Identity: "discord|discord_token_lock", WokeAt: now - 1}
	cases := []struct {
		name       string
		req        DecideRequest
		wantAction string
	}{
		{"first failure wakes", DecideRequest{
			Platform: "discord", ErrorCode: "discord_token_lock", Now: now}, ActionWake},
		{"same failure within cooldown suppresses", DecideRequest{
			Platform: "discord", ErrorCode: "discord_token_lock", CooldownSeconds: 3600,
			Now: now, Journal: []JournalEntry{entry}}, ActionSuppress},
		{"cooldown expired wakes again", DecideRequest{
			Platform: "discord", ErrorCode: "discord_token_lock", CooldownSeconds: 3600,
			Now: now, Journal: []JournalEntry{{Identity: "discord|discord_token_lock", WokeAt: 100}}}, ActionWake},
		{"different code same platform is a new incident", DecideRequest{
			Platform: "discord", ErrorCode: "gateway_disconnect", CooldownSeconds: 3600,
			Now: now, Journal: []JournalEntry{entry}}, ActionWake},
		{"empty platform and code drops", DecideRequest{Now: now}, ActionDrop},
		{"missing platform keeps code identity", DecideRequest{
			ErrorCode: "relay_disabled", Now: now}, ActionWake},
		{"zero cooldown disables the window", DecideRequest{
			Platform: "a", ErrorCode: "b", CooldownSeconds: 0,
			Now: now, Journal: []JournalEntry{{Identity: "a|b", WokeAt: now}}}, ActionWake},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := Decide(tc.req).Action; got != tc.wantAction {
				t.Fatalf("action=%q want %q", got, tc.wantAction)
			}
		})
	}
}

func TestIdentityIsNormalizedAcrossCasingAndSpace(t *testing.T) {
	resp := Decide(DecideRequest{Platform: "  Discord ", ErrorCode: " Token_Lock ", Now: 1})
	if resp.Identity != "discord|token_lock" {
		t.Fatalf("identity not normalized: %q", resp.Identity)
	}
}

func TestSuppressVerdictCarriesCooldownReason(t *testing.T) {
	resp := Decide(DecideRequest{
		Platform: "discord", ErrorCode: "x", CooldownSeconds: 3600, Now: 1_000_000,
		Journal: []JournalEntry{{Identity: "discord|x", WokeAt: 999_999}},
	})
	if resp.Reason != "cooldown" {
		t.Fatalf("suppress reason=%q want cooldown", resp.Reason)
	}
}

// TestWakePlanFieldsForPrompt mirrors the plan the Python consumer builds for
// a wake: the identity, the bounded redacted message, and the platform/code
// context the wake prompt names. Decide is the source for the first two.
func TestWakePlanFieldsForPrompt(t *testing.T) {
	resp := Decide(DecideRequest{
		Platform: "discord", ErrorCode: "discord_token_lock",
		ErrorMessage: "Another gateway is using this bot token (sk-live-ABC123def456).",
		Retryable:    false, Now: 1_000_000,
	})
	if resp.Action != ActionWake {
		t.Fatalf("action=%q want wake", resp.Action)
	}
	if resp.Identity != "discord|discord_token_lock" {
		t.Fatalf("identity=%q", resp.Identity)
	}
	if !strings.Contains(resp.RedactedMessage, "Another gateway is using this bot token") {
		t.Fatalf("redacted message lost its context: %q", resp.RedactedMessage)
	}
	if strings.Contains(resp.RedactedMessage, "sk-live-ABC123def456") {
		t.Fatalf("wake context leaked the credential: %q", resp.RedactedMessage)
	}
}

// --- Fire-site payload contract --------------------------------------------
//
// The gateway fatal boundary publishes exactly the frozen v1 keys
// (platform / error_code / error_message / retryable), each bounded, with the
// error message already egress-scrubbed. Decide consumes precisely that
// shape, so these tests pin the shape against Decide's own bounds — a drift
// in either side fails here.

func TestPayloadBoundsMatchDecideNormalization(t *testing.T) {
	// Fields longer than the wire bound are normalized, never rejected: a
	// 5 000-char adapter message and over-long identifiers must still decide.
	resp := Decide(DecideRequest{
		Platform:     strings.Repeat("p", MaxPlatformLen*4),
		ErrorCode:    strings.Repeat("c", MaxErrorCodeLen*4),
		ErrorMessage: strings.Repeat("m", MaxMessageLen*8),
		Now:          1,
	})
	if resp.Action == "" {
		t.Fatal("over-bounded payload must still decide")
	}
	if len(resp.RedactedMessage) > MaxMessageLen {
		t.Fatalf("redacted message over wire bound: %d", len(resp.RedactedMessage))
	}
	if len(resp.Identity) > MaxIdentityLen {
		t.Fatalf("identity over bound: %d", len(resp.Identity))
	}
}

func TestPayloadRetryableDoesNotAffectVerdict(t *testing.T) {
	// retryable is advisory context for the wake PROMPT, not an input to the
	// dedup/identity decision: both fatals of one cause share one incident.
	base := DecideRequest{Platform: "discord", ErrorCode: "discord_token_lock", Now: 1_000_000}
	a := Decide(base)
	base.Retryable = true
	b := Decide(base)
	if a.Identity != b.Identity || a.Action != b.Action {
		t.Fatalf("retryable leaked into the decision: %+v vs %+v", a, b)
	}
}

func TestPayloadMessageCarriesNoCredentialAfterScrub(t *testing.T) {
	// The fire-site contract's unconditional egress scrub is Decide's
	// RedactMessage: a payload echoing each credential family must surface
	// none of it.
	messages := []string{
		"discord token MTIzNDU2Nzg5MDEyMzQ1Njc4.OAbCdE.xKjL9mN2oP3qR4sT5uV6wX7yZ8 already in use",
		"slack auth failed for xoxb-123456789012-abcdefghijkl",
		"provider 401: sk-live-ABC123def456ghi789 rejected",
		"login failed for api_key=supersecretvalue99",
		"upstream said Authorization: Bearer abcdef1234567890abcdef",
		"password=hunter2hunter2 refused by relay",
	}
	for _, m := range messages {
		out := Decide(DecideRequest{Platform: "p", ErrorCode: "c", ErrorMessage: m, Now: 1}).RedactedMessage
		for _, leak := range []string{"MTIzNDU2Nzg5MDEyMzQ1Njc4", "xoxb-", "sk-live-", "supersecretvalue99", "abcdef1234567890abcdef", "hunter2hunter2"} {
			if strings.Contains(out, leak) {
				t.Fatalf("message %q leaked %q into %q", m, leak, out)
			}
		}
	}
}

// --- Consumer verdict-mapping contract -------------------------------------
//
// The consumer maps Decide's three-way verdict onto its own drain outcomes:
// wake -> persist-then-deliver, suppress -> absorb (no requeue), drop ->
// consume. These pin the mapping inputs.

func TestVerdictMappingCoversExactlyThreeActions(t *testing.T) {
	// Every Decide outcome is one of the three wire actions; the consumer
	// has a branch for each and treats anything else as consume. A fourth
	// action appearing here means the mapping is incomplete.
	reqs := []DecideRequest{
		{Platform: "p", ErrorCode: "c", Now: 1}, // wake
		{Platform: "", ErrorCode: "", Now: 1},   // drop
		{Platform: "p", ErrorCode: "c", Now: 100, CooldownSeconds: 10, // suppress
			Journal: []JournalEntry{{Identity: "p|c", WokeAt: 99}}},
	}
	seen := map[string]bool{}
	for _, r := range reqs {
		resp := Decide(r)
		switch resp.Action {
		case ActionWake, ActionSuppress, ActionDrop:
			seen[resp.Action] = true
		default:
			t.Fatalf("Decide produced unmapped action %q", resp.Action)
		}
	}
	if len(seen) != 3 {
		t.Fatalf("table did not exercise all three mapped actions: %v", seen)
	}
}

func TestSuppressIsAbsorbNotRetry(t *testing.T) {
	// A suppress verdict carries the incident identity and a reason, so the
	// consumer can absorb it terminally WITHOUT requeue — distinct from a
	// transient helper error, which carries no identity.
	journal := []JournalEntry{{Identity: "discord|x", WokeAt: 999_999}}
	resp := Decide(DecideRequest{
		Platform: "discord", ErrorCode: "x", CooldownSeconds: 3600, Now: 1_000_000, Journal: journal,
	})
	if resp.Action != ActionSuppress || resp.Identity == "" || resp.Reason == "" {
		t.Fatalf("suppress must carry identity+reason for terminal absorb: %+v", resp)
	}
}

// --- Drain requeue-cap contract --------------------------------------------
//
// The drain requeues a "retry" verdict with a bumped attempt counter up to a
// small cap, then goes terminal. The cap's semantic bound is pinned here:
// an incident identity that keeps failing must converge to terminal in a
// bounded number of decisions, never spin.

func TestRetryBudgetConvergesWithinCap(t *testing.T) {
	// Model the drain: while the consumer says "retry" (here: a persistently
	// unjournalable wake), the event re-enters with attempts+1. The cap is
	// the drain's MAX; this asserts the decision layer gives the drain a
	// stable identity to count against on every pass, so the counter — not
	// the identity — carries the state.
	const drainCap = 3
	req := DecideRequest{Platform: "discord", ErrorCode: "discord_token_lock", Now: 1_000_000}
	first := Decide(req)
	for attempts := 1; attempts <= drainCap; attempts++ {
		resp := Decide(req)
		if resp.Identity != first.Identity {
			t.Fatalf("identity drifted between attempts: %q vs %q", resp.Identity, first.Identity)
		}
	}
	// After the cap the drain consumes; the identity never minted a second
	// incident for the same cause, which is what makes the cap sound.
	if got := Decide(req).Identity; got != first.Identity {
		t.Fatalf("post-cap identity unstable: %q", got)
	}
}

// --- Self-wake guard contract ----------------------------------------------
//
// An incident born from the wake consumption itself must never re-enter.
// The enqueue hook drops payloads stamped with the consumer's origin; the
// decision layer's part is that such an event, were it ever decided, would
// still be a stable single incident — so a leaked self-incident suppresses
// against its own journal entry rather than looping.

func TestSelfIncidentSuppressesAgainstOwnJournalEntry(t *testing.T) {
	req := DecideRequest{
		Platform: "discord", ErrorCode: "discord_token_lock",
		CooldownSeconds: 3600, Now: 1_000_000,
	}
	first := Decide(req)
	journal, err := LoadJournal(AppendJournal(Journal{}, JournalEntry{Identity: first.Identity, WokeAt: req.Now}))
	if err != nil {
		t.Fatalf("LoadJournal: %v", err)
	}
	req.Journal = journal.Entries
	if second := Decide(req); second.Action != ActionSuppress {
		t.Fatalf("self-incident refire must suppress: %+v", second)
	}
}
