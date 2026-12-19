// Package cronfailureping is the canonical Go twin of the cron
// failure-notice owner-ping decision: whether a cron FAILURE-lane notice
// delivered to a chat platform mentions the job's origin user, so the
// platform actually notifies them that the job died.
//
// The Python twin (cron/failure_mention.py) is what the scheduler executes
// (deployments — pip, docker — carry no Go toolchain, the same arrangement
// as every other internal/* twin); this package is the executable
// reference. The Python contract test
// (tests/cron/test_failure_notice_go_twins.py) pipes every shared-table
// record (testdata/cases.json) through cmd/cronfailureping and asserts the
// Python twin renders the identical decision, and the Go tests run the same
// table as a second cross-check.
//
// Contract (shared byte-for-byte with the Python twin):
//
//   - Only the failure lane pings. A successful run's delivery never gains
//     a mention: for_failure false yields no mention, whatever the rest of
//     the input says.
//   - The ping target is the job's ORIGIN user — the chat user who
//     scheduled the job — and only when the delivery target sits on the
//     SAME platform as the origin. A user id is meaningless across
//     platforms; a cross-platform failure target mentions nobody. The
//     platform comparison is ASCII case-insensitive.
//   - No origin user id (API/script jobs), a whitespace-only id, no origin
//     platform, or no target platform: no mention; the notice delivers
//     unchanged.
//   - The id passes through verbatim (surrounding whitespace trimmed): id
//     SHAPE is the receiving platform adapter's business — Discord
//     snowflakes are numeric, Matrix ids are not — so the decision never
//     validates digits.
//   - Output shape is fixed: mention_user_id is always present, "" when
//     the notice mentions nobody. Consumers compare whole decisions.
package cronfailureping

import "strings"

// Input is everything the decision is allowed to know: which lane the
// notice rides, where it is being delivered, and who the job's origin user
// is. Target resolution and the send itself stay in the scheduler and the
// platform adapters; by the time Decide runs, the lane and the target are
// settled facts.
type Input struct {
	// ForFailure is true only for the failure lane: failure summaries,
	// crash failures, interrupted-run notices, blocked-config alerts.
	ForFailure bool `json:"for_failure"`
	// TargetPlatform is the delivery target's platform ("discord").
	TargetPlatform string `json:"target_platform"`
	// OriginPlatform is the platform the job was scheduled from ("" when
	// the job has no captured origin).
	OriginPlatform string `json:"origin_platform"`
	// OriginUserID is the origin's user id as that platform knows it (""
	// when the origin carries none).
	OriginUserID string `json:"origin_user_id"`
}

// Decision is the ping plan for one notice.
type Decision struct {
	// MentionUserID is the user id the notice must mention, "" for no
	// mention (success lane, cross-platform target, no origin user).
	MentionUserID string `json:"mention_user_id"`
}

// Decide renders the ping plan for one cron notice.
func Decide(in Input) Decision {
	if !in.ForFailure {
		return Decision{}
	}
	uid := strings.TrimSpace(in.OriginUserID)
	if uid == "" || in.TargetPlatform == "" || in.OriginPlatform == "" {
		return Decision{}
	}
	if !strings.EqualFold(in.TargetPlatform, in.OriginPlatform) {
		return Decision{}
	}
	return Decision{MentionUserID: uid}
}
