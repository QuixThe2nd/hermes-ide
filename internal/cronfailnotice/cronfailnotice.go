// Package cronfailnotice is the Go contract twin of the pure notice decisions
// and copy composition in cron/scheduler_failure_copy.py (the Python runtime
// NEVER imports this package).
//
// The fork policy allows new runtime capability only in Go, but the cron
// scheduler is Python and stays Python for now; the twin keeps the
// failure-notice contract reviewable and testable in Go without growing
// production Python.
//
// Contract (shared with the Python twin):
//
//   - Inner-error precedence: a status code is the OUTER envelope. A 429
//     whose body carries a litellm/provider NotFoundError or the
//     "model_not_found" code classifies as the inner missing-model error,
//     never as a rate limit. Python's own ModuleNotFoundError /
//     FileNotFoundError are NOT missing models; they keep their own notices.
//   - Fallback-chain truth: a body reporting "Fallback to X ... also failed"
//     or deployments in cooldown means the route AND its fallbacks were all
//     unavailable; the notice must not claim "no backup provider is
//     configured" there, nor when a configured chain lost. The exhausted
//     phrase is included whenever the body reports the chain, regardless of
//     the inner cause's transience (a missing-model verdict that also
//     exhausted the chain is both facts at once).
//   - Rerun promise: a one-shot whose schedule is finished (finite repeat
//     budget consumed — claim_dispatch() pre-consumes the current slot) must
//     not be promised a "next scheduled time"; a recurring job is terminal
//     when this run exhausts its budget (mark_job_run increments after the
//     notice). Unknown schedule shapes fail open to the recurring wording.
//     The terminal wording applies to EVERY provider failure with no further
//     firing, not only transient ones; the two wordings never appear together.
//   - Owner mention: failure notices prepend "<@user_id> " for origins on
//     mention-capable platforms (discord, slack) — the same convention the
//     gateway's clarify/starts paths use — and only for a bare alphanumeric
//     user id, so a hand-edited jobs.json cannot break out of the markup.
//   - Copy composition: the status/type rebuild, backup-provider phrase,
//     rerun line, per-reason action table, and notice bodies are stated once
//     here and mirrored string-for-string by the Python module.
//
// Both twins replay the shared table in testdata/notice_cases.json:
//   - the Go side replays it directly in cronfailnotice_test.go;
//   - the Python side replays it through cmd/cronfailnotice from
//     tests/cron/test_cron_failure_notice_go_contract.py.
//
// When a decision changes, change BOTH twins AND the table in the same commit;
// the Python contract test pins identical outputs across every case.
package cronfailnotice

import (
	"regexp"
	"strings"
)

// InnerModelNotFound reports whether the failure text wraps a missing-model
// verdict. A proxy status code is the OUTER envelope: a 429 whose body carries
// "litellm.NotFoundError" / "model_not_found" is a missing model wearing a
// throttle's status code (the 2026-12-19 'belt reminder' incident, job
// 5439eadb5ef9). Status-first classification would call it a rate limit and
// prescribe the wrong fix.
//
// Python twin: cron/scheduler_failure_copy.py::inner_model_not_found.
// Provider-side missing-model verdicts only: the litellm/provider wrapper type
// or the JSON error code. A bare "notfounderror" substring would false-positive
// on Python's own ModuleNotFoundError / FileNotFoundError (import skew, missing
// files), which are NOT missing models and have their own notices.
var innerModelNotFoundRE = regexp.MustCompile(`(?i)(litellm|openai|anthropic)\.notfounderror|\bmodel_not_found\b`)

func InnerModelNotFound(text string) bool {
	return innerModelNotFoundRE.MatchString(text)
}

// FallbackChainExhausted reports whether the body itself reports a proxy-side
// fallback chain that also failed ("Fallback to X, Y also failed") or every
// deployment sitting in cooldown. Then "no backup provider is configured" is a
// lie: the model route AND its fallbacks were all unavailable.
//
// Python twin: cron/scheduler_failure_copy.py::proxy_fallback_chain_exhausted.
var (
	fallbackAlsoFailedRE  = regexp.MustCompile(`(?i)fallback(\s+to)?\b[^.\n]{0,300}\balso failed`)
	deploymentsCooldownRE = regexp.MustCompile(`(?i)deployments?\b[^.\n]{0,200}\bcooldown`)
)

func FallbackChainExhausted(text string) bool {
	return fallbackAlsoFailedRE.MatchString(text) || deploymentsCooldownRE.MatchString(text)
}

// WillRunAgain reports whether another scheduled firing follows THIS run.
//
// A one-shot is terminal after this run unless a finite repeat budget still has
// firings left — claim_dispatch() pre-consumes the current slot, so `completed`
// already counts it. A recurring job's budget is incremented by mark_job_run
// AFTER the notice is composed, so this run is the last when the budget is
// exhausted by it (jobs.py::_advance_after_run retires the job). Unknown
// schedule shapes fail open to the recurring wording.
//
// `times` is nil when the job has no finite repeat budget.
//
// Python twin: cron/scheduler_failure_copy.py::will_run_again.
func WillRunAgain(kind string, times *int, completed int) bool {
	kind = strings.ToLower(kind)
	finite := times != nil && *times > 0
	switch kind {
	case "once":
		return finite && completed < *times
	case "cron", "interval":
		return !finite || completed+1 < *times
	default:
		return true
	}
}

// mentionPlatforms: platforms whose user-mention markup is "<@user_id>" — the
// same prefix the gateway's clarify/starts paths use, so failure notices reuse
// one convention.
var mentionPlatforms = map[string]bool{"discord": true, "slack": true}

var mentionSafeID = regexp.MustCompile(`^[A-Za-z0-9]+$`)

// OwnerMention returns the "<@user_id> " ping prefix for the job's owner, or "".
// Only for origins on mention-capable platforms with a plausible id — a bare
// alphanumeric token, so a hand-edited jobs.json user_id cannot break out of the
// mention markup into notice text.
//
// Python twin: cron/scheduler_failure_copy.py::owner_mention_prefix.
func OwnerMention(platform, userID string) string {
	platform = strings.ToLower(strings.TrimSpace(platform))
	userID = strings.TrimSpace(userID)
	if mentionPlatforms[platform] && mentionSafeID.MatchString(userID) {
		return "<@" + userID + "> "
	}
	return ""
}
