// Package inboxping is the canonical statement of the hermes_starts
// owner-ping contract: who gets mentioned when the agent opens a new inbox
// conversation, and when the opening must be refused instead.
//
// This is the Go twin of the pure decision in
// plugins/hermes_starts/owner.py. The Python module is what the runtime
// executes (deployments — pip, docker — carry no Go toolchain, the same
// arrangement as every other internal/* twin); this package is the
// executable reference. The Python contract test
// (tests/plugins/hermes_starts/test_inbox_ping_contract.py) pipes every
// shared-table record (testdata/cases.json) through cmd/inboxping and
// asserts the Python twin renders the identical decision, and the Go tests
// run the same table as a second cross-check.
//
// Contract (shared byte-for-byte with the Python twin):
//
//   - The ping target is ALWAYS the bot's owner: the Discord application
//     owner behind the bot token, read from GET /applications/@me. When the
//     application is team-owned, the owner is team.owner_user_id — the
//     top-level owner of a team-owned app is a team pseudo-user and must
//     never be pinged. Only numeric snowflakes are accepted; anything else
//     (empty, whitespace, non-digit, wrong JSON type) is "no owner".
//   - A live lookup that yields no usable owner falls back to the owner
//     persisted in plugin state from an earlier successful lookup, and the
//     decision carries a warning naming the persisted owner. With neither a
//     live owner nor a valid persisted one, the decision is a REFUSAL:
//     hermes_starts never posts an opening the owner is not pinged about,
//     because a start the human never sees is the bug this contract exists
//     to kill.
//   - The configured mention_user_id survives only as an EXTRA target:
//     it can add a second ping, it can never remove or replace the owner.
//     A configured value equal to the owner is deduped to one mention; a
//     non-numeric value is ignored entirely.
//   - Targets are ordered owner-first. The anchor prefix is every target's
//     mention joined by a single space and terminated by one newline
//     ("<@owner> <@extra>\n"), so the ping never sits alone as the anchor
//     text — the plugin splits the opening with the prefix length reserved
//     and prepends it afterwards.
//   - Output shape is fixed and fully populated: ok, owner, owner_source
//     ("live" | "persisted" | ""), targets, prefix, warning, refusal.
//     Consumers compare whole decisions, not subsets.
package inboxping

import (
	"fmt"
	"strings"
)

// Input is everything the decision is allowed to know. HTTP, state I/O and
// the Discord calls themselves stay in the plugin; by the time Decide runs,
// the lookup has already succeeded or failed.
type Input struct {
	// LookupOK reports whether GET /applications/@me returned a parseable
	// payload at all. HTTP errors, URL errors and timeouts all arrive as
	// LookupOK == false with LookupError describing the failure.
	LookupOK bool `json:"lookup_ok"`
	// LookupError is the short failure reason ("HTTP 401", "timeout").
	LookupError string `json:"lookup_error"`
	// Application is the decoded /applications/@me payload when LookupOK.
	Application map[string]any `json:"application"`
	// PersistedOwner is the owner recorded in plugin state by an earlier
	// successful lookup ("" when none).
	PersistedOwner string `json:"persisted_owner"`
	// ExtraID is the raw configured mention_user_id — unvalidated on
	// purpose: whether it is a usable snowflake is this decision's call.
	ExtraID string `json:"extra_id"`
}

// Decision is the resolved ping plan for one start.
type Decision struct {
	// OK is false only on refusal; every other field is then at its zero
	// value except Refusal.
	OK bool `json:"ok"`
	// Owner is the bot owner's snowflake — targets[0].
	Owner string `json:"owner"`
	// OwnerSource records where the owner came from: "live" (this lookup)
	// or "persisted" (state fallback). The plugin persists the owner only
	// on "live".
	OwnerSource string `json:"owner_source"`
	// Targets is every user to mention and add to the thread, owner first.
	Targets []string `json:"targets"`
	// Prefix is the anchor mention prefix, newline-terminated.
	Prefix string `json:"prefix"`
	// Warning is non-empty when the persisted fallback was used.
	Warning string `json:"warning"`
	// Refusal is non-empty when OK is false: the explicit reason no start
	// may be posted.
	Refusal string `json:"refusal"`
}

// Decide resolves the ping plan for one start.
func Decide(in Input) Decision {
	if owner, ok := liveOwner(in); ok {
		return allow(in, owner, "live", "")
	}
	reason := in.failureReason()
	persisted := Snowflake(in.PersistedOwner)
	if persisted == "" {
		return Decision{
			OK:      false,
			Targets: []string{},
			Refusal: fmt.Sprintf(
				"could not determine the bot owner's Discord user id (%s); "+
					"refusing to post the start without the owner ping",
				reason,
			),
		}
	}
	return allow(in, persisted, "persisted", fmt.Sprintf(
		"bot owner lookup failed (%s); using the persisted owner %s",
		reason, persisted,
	))
}

// allow builds the owner-first decision: the configured extra target rides
// along only when it is a valid snowflake that differs from the owner.
func allow(in Input, owner, source, warning string) Decision {
	targets := []string{owner}
	if extra := Snowflake(in.ExtraID); extra != "" && extra != owner {
		targets = append(targets, extra)
	}
	mentions := make([]string, len(targets))
	for i, target := range targets {
		mentions[i] = "<@" + target + ">"
	}
	return Decision{
		OK:          true,
		Owner:       owner,
		OwnerSource: source,
		Targets:     targets,
		Prefix:      strings.Join(mentions, " ") + "\n",
		Warning:     warning,
	}
}

// liveOwner extracts the owner from a successful lookup. A team object owns
// the verdict entirely when present: a team-owned app's top-level owner is
// the team's pseudo-user, so an unusable team.owner_user_id means "no live
// owner", never "fall back to the pseudo-user".
func liveOwner(in Input) (string, bool) {
	if !in.LookupOK || in.Application == nil {
		return "", false
	}
	if teamRaw, present := in.Application["team"]; present && teamRaw != nil {
		team, _ := teamRaw.(map[string]any)
		if team == nil {
			return "", false
		}
		owner := Snowflake(stringField(team, "owner_user_id"))
		return owner, owner != ""
	}
	ownerMap, _ := in.Application["owner"].(map[string]any)
	if ownerMap == nil {
		return "", false
	}
	owner := Snowflake(stringField(ownerMap, "id"))
	return owner, owner != ""
}

// failureReason describes why no live owner was resolved, for warnings and
// refusals. A lookup that succeeded but carried no usable owner says so;
// a failed lookup names its error, or "unknown error".
func (in Input) failureReason() string {
	if in.LookupOK {
		return "the application response carried no usable owner"
	}
	if reason := strings.TrimSpace(in.LookupError); reason != "" {
		return reason
	}
	return "unknown error"
}

// Snowflake normalizes a candidate Discord user id: trimmed, and accepted
// only when every remaining character is an ASCII digit.
func Snowflake(raw string) string {
	s := strings.TrimSpace(raw)
	if s == "" {
		return ""
	}
	for _, r := range s {
		if r < '0' || r > '9' {
			return ""
		}
	}
	return s
}

// stringField reads a string map value, treating wrong JSON types as absent.
func stringField(m map[string]any, key string) string {
	s, _ := m[key].(string)
	return s
}
