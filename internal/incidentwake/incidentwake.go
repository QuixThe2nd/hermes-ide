// Package incidentwake owns the wake decision for gateway adapter fatal
// incidents: given one bounded failure observation and the durable incident
// journal, it normalizes the fields, redacts anything credential-shaped from
// the error message, derives a stable incident identity, and decides whether
// the failure should wake an investigating agent (action "wake"), be
// absorbed by an open incident window (action "suppress"), or is malformed
// enough to drop (action "drop").
//
// This is the canonical, executed implementation — the consumer
// (plugins/inbox_sparks) pipes one DecideRequest through the
// cmd/incidentwake helper binary resolved via gateway/gobuild.py and treats
// the returned DecideResponse as authoritative; Python never re-implements
// the dedup/cooldown rules. Running the decision off the gateway's Python
// heap keeps the dedup math, redaction and journal parsing in one audited
// place and keeps the consumer a thin scheduler.
//
// Contract (shared with the Python consumer and its contract tests):
//
//   - Field normalization is total: any JSON-typed or missing input coerces
//     to the field's zero value, never an error (the fatal path must not be
//     able to crash the consumer with garbage).
//   - Redaction is UNCONDITIONAL and bounded: credential-shaped material
//     (Discord/Slack bot tokens, sk-/key/bearer secrets, key=value pairs,
//     Authorization-style headers) is replaced with [REDACTED] before the
//     message is truncated to MaxMessageLen. The emitted RedactedMessage
//     must never contain the raw secret.
//   - Identity is platform|error_code — a re-fatal of the same cause on the
//     same platform is the SAME incident; a different cause is a new one.
//   - Dedup is windowed: a wake for an identity already in the journal with
//     woke_at inside the cooldown suppresses; an entry older than the
//     cooldown wakes again (the incident resolved and recurred).
//   - Unjournalable decisions: a wake that cannot be persisted is downgraded
//     to suppress by the CONSUMER (it re-checks JournalWake's error), so a
//     broken journal can never turn into an every-failure wake loop.
//   - Malformed input (no platform AND no error_code) is "drop": nothing to
//     investigate, nothing to persist.
package incidentwake

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"regexp"
	"sort"
	"strings"
	"time"
)

// Action names are the wire contract with the Python consumer.
const (
	ActionWake     = "wake"
	ActionSuppress = "suppress"
	ActionDrop     = "drop"
)

// Bounds. MaxMessageLen matches the Python enqueue bound so a message that
// passed the queue stays whole through the helper; redaction runs BEFORE the
// truncation so a secret spanning the cut is still scrubbed.
const (
	MaxMessageLen   = 500
	MaxPlatformLen  = 64
	MaxErrorCodeLen = 128
	MaxIdentityLen  = 192
	MaxJournalBytes = 1 << 20
)

// JournalEntry is one persisted wake. Unparseable lines in the journal file
// are dropped by LoadJournal, never fatal — a corrupt journal degrades to
// "no history" rather than blocking wakes forever.
type JournalEntry struct {
	Identity string `json:"identity"`
	WokeAt   int64  `json:"woke_at"`
}

// Journal is the parsed ~/.hermes/inbox_sparks/incidents.jsonl content.
type Journal struct {
	Entries []JournalEntry
}

// DecideRequest is the helper's stdin payload.
type DecideRequest struct {
	Platform        string         `json:"platform"`
	ErrorCode       string         `json:"error_code"`
	ErrorMessage    string         `json:"error_message"`
	Retryable       bool           `json:"retryable"`
	CooldownSeconds int64          `json:"cooldown_seconds"`
	Now             int64          `json:"now"`
	Journal         []JournalEntry `json:"journal"`
	ExtraSecrets    []string       `json:"extra_secrets"`
}

// DecideResponse is the helper's stdout payload; every field is always
// present so consumers compare whole decisions.
type DecideResponse struct {
	Action          string `json:"action"`
	Identity        string `json:"identity"`
	Reason          string `json:"reason"`
	RedactedMessage string `json:"redacted_message"`
}

// normalize coerces a field to a trimmed, length-bounded string. JSON
// decoding already guarantees stringiness for these fields; this guards the
// Go API surface (tests, future callers) against exotic inputs.
func normalize(value string, maxLen int) string {
	value = strings.TrimSpace(value)
	if len(value) > maxLen {
		value = value[:maxLen]
	}
	return value
}

// Credential-shaped patterns. Order matters only for readability; every
// match is replaced with the same marker. Each pattern exists because a real
// adapter error has echoed that shape (bot tokens in "already in use"
// messages, provider keys in 401 bodies).
var redactionPatterns = []*regexp.Regexp{
	// Discord bot tokens: three base64-ish segments.
	regexp.MustCompile(`[MN][A-Za-z0-9_-]{23,}\.[A-Za-z0-9_-]{6}\.[A-Za-z0-9_-]{20,}`),
	// Slack tokens: xox[baprs]-..., xapp-...
	regexp.MustCompile(`xox[baprs]-[A-Za-z0-9-]{10,}`),
	regexp.MustCompile(`xapp-[A-Za-z0-9-]{10,}`),
	// Generic API keys: sk-..., pk-..., key-..., bearer payloads.
	regexp.MustCompile(`(?i)\bsk-[A-Za-z0-9_-]{8,}\b`),
	regexp.MustCompile(`(?i)\bpk-[A-Za-z0-9_-]{8,}\b`),
	regexp.MustCompile(`(?i)\bbearer\s+[A-Za-z0-9._~-]{8,}`),
	// Authorization-style headers and key=value credential pairs embedded in
	// a message ("token=abc", "api_key: xyz", "password: ...").
	regexp.MustCompile(`(?i)(authorization|token|api[-_]?key|secret|password|passwd|credential)s?\s*[:=]\s*[^\s,;"']{4,}`),
	// Long unbroken opaque strings (hex/base64-ish) — the fallback for
	// credential material in a shape no explicit pattern names. 24+ chars so
	// ordinary English words and error codes survive.
	regexp.MustCompile(`\b[A-Za-z0-9+/=_-]{48,}\b`),
}

const redactedMarker = "[REDACTED]"

// RedactMessage scrubs credential-shaped material, then any explicitly
// supplied extra secrets (literal containment, longest first so a secret
// that is a prefix of another still removes both), then truncates to
// MaxMessageLen. It must be impossible for raw secret material to survive
// into RedactedMessage.
func RedactMessage(message string, extraSecrets []string) string {
	out := message
	for _, re := range redactionPatterns {
		out = re.ReplaceAllString(out, redactedMarker)
	}
	extras := make([]string, 0, len(extraSecrets))
	for _, s := range extraSecrets {
		if s = strings.TrimSpace(s); len(s) >= 4 {
			extras = append(extras, s)
		}
	}
	sort.Slice(extras, func(i, j int) bool { return len(extras[i]) > len(extras[j]) })
	for _, s := range extras {
		out = strings.ReplaceAll(out, s, redactedMarker)
	}
	out = strings.TrimSpace(out)
	if len(out) > MaxMessageLen {
		out = out[:MaxMessageLen]
	}
	return out
}

// IncidentIdentity is the dedup key: platform and error code, lower-cased
// and bounded. Two fatals with the same identity are one incident.
func IncidentIdentity(platform, errorCode string) string {
	platform = strings.ToLower(normalize(platform, MaxPlatformLen))
	errorCode = strings.ToLower(normalize(errorCode, MaxErrorCodeLen))
	identity := platform + "|" + errorCode
	if len(identity) > MaxIdentityLen {
		// Replace the tail with a stable hash: a plain cut would collide two
		// distinct long codes that share a prefix.
		sum := sha256.Sum256([]byte(identity))
		identity = identity[:MaxIdentityLen-9] + "#" + hex.EncodeToString(sum[:4])
	}
	return identity
}

// LoadJournal parses the incidents.jsonl content. Unparseable lines are
// skipped (a torn write from a crash mid-append must not poison history).
// Oversized content is refused outright — the journal is append-only and
// small; a megabyte-plus file means something else wrote there.
func LoadJournal(raw []byte) (Journal, error) {
	if len(raw) > MaxJournalBytes {
		return Journal{}, fmt.Errorf("journal too large: %d bytes", len(raw))
	}
	var entries []JournalEntry
	for _, line := range strings.Split(string(raw), "\n") {
		line = strings.TrimSpace(line)
		if line == "" {
			continue
		}
		var entry JournalEntry
		if err := json.Unmarshal([]byte(line), &entry); err != nil {
			continue
		}
		if entry.Identity == "" {
			continue
		}
		entries = append(entries, entry)
	}
	return Journal{Entries: entries}, nil
}

// LastWokeAt returns the most recent woke_at for identity, or 0. Identities
// compare exactly: IncidentIdentity's truncation is deterministic, so the
// journal and the live decision always derive the same key for the same
// incident.
func (j Journal) LastWokeAt(identity string) int64 {
	var latest int64
	for _, e := range j.Entries {
		if e.Identity == identity && e.WokeAt > latest {
			latest = e.WokeAt
		}
	}
	return latest
}

// AppendJournal renders one journal line (no trailing newline handling —
// callers join on "\n").
func AppendJournal(j Journal, entry JournalEntry) []byte {
	var b strings.Builder
	for _, e := range j.Entries {
		raw, err := json.Marshal(e)
		if err != nil {
			continue
		}
		b.Write(raw)
		b.WriteByte('\n')
	}
	raw, err := json.Marshal(entry)
	if err == nil {
		b.Write(raw)
		b.WriteByte('\n')
	}
	return []byte(b.String())
}

// JournalWake is the pure decision: given the failure's identity and the
// journal, wake or suppress. now is seconds since epoch; cooldownSeconds <= 0
// disables the window (every failure wakes).
func JournalWake(identity string, journal Journal, now, cooldownSeconds int64) (action, reason string) {
	if identity == "" || identity == "|" {
		return ActionDrop, "no identity"
	}
	last := journal.LastWokeAt(identity)
	if last > 0 && cooldownSeconds > 0 && now-last < cooldownSeconds {
		return ActionSuppress, "cooldown"
	}
	return ActionWake, ""
}

// Decide is the full contract: normalize, redact, identify, dedup.
func Decide(req DecideRequest) DecideResponse {
	platform := normalize(req.Platform, MaxPlatformLen)
	errorCode := normalize(req.ErrorCode, MaxErrorCodeLen)
	redacted := RedactMessage(req.ErrorMessage, req.ExtraSecrets)

	resp := DecideResponse{RedactedMessage: redacted}
	if platform == "" && errorCode == "" {
		resp.Action = ActionDrop
		resp.Reason = "no platform or error code"
		return resp
	}
	resp.Identity = IncidentIdentity(platform, errorCode)
	now := req.Now
	if now <= 0 {
		now = time.Now().Unix()
	}
	resp.Action, resp.Reason = JournalWake(
		resp.Identity, Journal{Entries: req.Journal}, now, req.CooldownSeconds,
	)
	return resp
}
