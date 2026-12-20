// notice_copy.go is the Go twin of the failure-notice copy composition in
// cron/scheduler_failure_copy.py: the status/type rebuild the classifier keys
// on, the backup-provider phrase, the rerun line, the per-reason action table,
// and the standalone notice bodies. The Python module is what the runtime
// executes; this twin is the reviewable/testable statement of the same
// contract, replayed field-for-field against the shared table by both sides
// (see the package doc).
package cronfailnotice

import (
	"fmt"
	"regexp"
	"strconv"
	"strings"
)

// --- classifier rebuild -------------------------------------------------------

// httpStatusInTextRE mirrors _HTTP_STATUS_IN_TEXT: a whole-token HTTP code
// after "HTTP" / "Error code" / "status" (a bare 429 inside a job id or hash
// never counts, #83188).
var httpStatusInTextRE = regexp.MustCompile(`(?i)(?:\bHTTP\b|\bError code\b|\bstatus(?: code)?\b)\W{0,3}(\b[45]\d\d\b)`)

// leadingExcTypeRE mirrors _LEADING_EXC_TYPE: a leading
// "ReadTimeout:"-style type prefix.
var leadingExcTypeRE = regexp.MustCompile(`^(?:[\w.]+\.)?([A-Z]\w*(?:Error|Timeout|Exception))\s*:`)

// HTTPStatusInText returns the rebuilt provider status code embedded in a
// failure text, or ok=false when the text carries none.
func HTTPStatusInText(text string) (status int, ok bool) {
	m := httpStatusInTextRE.FindStringSubmatch(text)
	if m == nil {
		return 0, false
	}
	status, err := strconv.Atoi(m[1])
	if err != nil {
		return 0, false
	}
	return status, true
}

// LeadingExcType returns the leading Python-style exception type name the
// classifier rebuilds its typed exception from, or "" when the text does not
// start with one.
func LeadingExcType(text string) string {
	m := leadingExcTypeRE.FindStringSubmatch(text)
	if m == nil {
		return ""
	}
	return m[1]
}

// --- backup-provider phrase ---------------------------------------------------

// BackupPhrase is the backup-provider clause of a provider-failure notice.
//
// Three truths only: the error body reporting a proxy-side fallback chain that
// also failed means the route AND its fallbacks were all unavailable (saying
// "no backup is configured" would be a lie, the 2026-12-19 'belt reminder'
// incident); a configured chain that lost says so; otherwise the notice names
// how to add one. Config-read failures fail open to chain_configured=true.
//
// Python twin: cron/scheduler_failure_copy.py::backup_phrase.
func BackupPhrase(chainExhausted, chainConfigured bool) string {
	if chainExhausted {
		return "The model route and its fallbacks were all unavailable."
	}
	if chainConfigured {
		return "No backup provider succeeded either."
	}
	return "No backup provider is configured — add one with `hermes fallback add`, " +
		"or set a cron-wide default via `cron.model` + `cron.model_provider` in config.yaml."
}

// --- rerun promise ------------------------------------------------------------

// RerunLine is the rerun sentence of a transient-failure notice. A one-shot
// whose schedule is finished must not be promised a "next scheduled time" it
// does not have.
//
// Python twin: cron/scheduler_failure_copy.py::rerun_line.
func RerunLine(jobID string, willRunAgain bool) string {
	if willRunAgain {
		return fmt.Sprintf(
			"It will run again at its next scheduled time; "+
				"`hermes cron run %s` tries now.", jobID)
	}
	return fmt.Sprintf(
		"It will not run again — its schedule is finished. "+
			"Retry it manually with `hermes cron run %s`.", jobID)
}

// --- per-reason action table ----------------------------------------------------

// transientReasons mirrors _TRANSIENT_REASONS: provider verdicts that may clear
// on their own, so the notice talks about the next firing instead of a fix.
var transientReasons = map[string]bool{
	"timeout": true, "rate_limit": true, "upstream_rate_limit": true,
	"overloaded": true, "server_error": true,
}

// TransientReason reports whether a provider verdict is transient.
func TransientReason(reason string) bool { return transientReasons[reason] }

// providerFailureActions mirrors _PROVIDER_FAILURE_ACTION: what to do per
// non-transient reason. Templates keep the Python "{job_id}" / "{relogin}"
// placeholders verbatim so the two tables cannot drift apart string-by-string.
var providerFailureActions = map[string]string{
	"billing": "Top up or wait for the limit to reset, or switch the fleet provider with " +
		"`cron.model_provider` in config.yaml.",
	"billing_unverified": "Top up or wait for the limit to reset, or switch the fleet provider with " +
		"`cron.model_provider` in config.yaml.",
	"auth": "Sign in again with /login (or `{relogin}` in a terminal), or switch the fleet provider " +
		"with `cron.model_provider` in config.yaml, then " +
		"`hermes cron run {job_id}` to retry.",
	"auth_permanent": "Sign in again with /login (or `{relogin}` in a terminal), or switch the fleet provider " +
		"with `cron.model_provider` in config.yaml, then " +
		"`hermes cron run {job_id}` to retry.",
	"model_not_found": "Pick another model with `hermes model <name>` or `cron.model` in config.yaml.",
	"upstream_blocked": "A firewall in front of the provider blocked the request (not your key): set a User-Agent " +
		"via `extra_headers` on the provider's custom_providers entry, or switch the fleet " +
		"provider with `cron.model_provider` in config.yaml.",
	"context_overflow":  "Shorten the job's prompt with `hermes cron edit {job_id} --prompt <text>`.",
	"payload_too_large": "Shorten the job's prompt with `hermes cron edit {job_id} --prompt <text>`.",
	"content_policy_blocked": "Reword the job's prompt with `hermes cron edit {job_id} --prompt <text>`, or pick another " +
		"model with `hermes model <name>` or `cron.model` in config.yaml.",
}

// defaultFailureAction mirrors _DEFAULT_FAILURE_ACTION.
const defaultFailureAction = "Run it again with `hermes cron run {job_id}`, or edit it with `hermes cron edit {job_id}`."

// ProviderFailureAction is the what-to-do sentence for a NON-transient provider
// reason (unknown reasons fall back to the default, exactly like the Python
// table's .get with _DEFAULT_FAILURE_ACTION).
//
// Python twin: cron/scheduler_failure_copy.py::provider_failure_action.
func ProviderFailureAction(reason, jobID, relogin string) string {
	tpl, ok := providerFailureActions[reason]
	if !ok {
		tpl = defaultFailureAction
	}
	return strings.NewReplacer("{job_id}", jobID, "{relogin}", relogin).Replace(tpl)
}

// --- notice assembly -------------------------------------------------------------

// ProviderFailureNotice assembles the full provider-failure notice. The cause
// gloss is an INPUT: it is owned by the shared turn-failure copy (Go twin
// internal/turnfailure), so both cron twins take it pre-composed and the
// shared table pins the assembled result. chainExhausted reports that the
// error body itself names the proxy-side fallback chain failing: the
// exhausted phrase then belongs in EVERY provider notice (a missing-model
// verdict that also exhausted the chain is both facts at once), not only in
// the transient branch. A finished one-shot (willRunAgain=false) gets the
// terminal rerun wording for non-transient reasons too — never both
// contradictory lines.
//
// Python twin: cron/scheduler_failure_copy.py::provider_failure_notice (for
// reasons whose cause is not None).
func ProviderFailureNotice(jobName, jobID, reason, cause, backupPhrase string, willRunAgain, chainExhausted bool, relogin string) string {
	var action string
	if TransientReason(reason) {
		action = backupPhrase + " " + RerunLine(jobID, willRunAgain)
	} else {
		action = ProviderFailureAction(reason, jobID, relogin)
		if chainExhausted {
			action = backupPhrase + " " + action
		}
		if !willRunAgain {
			action = action + " " + RerunLine(jobID, willRunAgain)
		}
	}
	return fmt.Sprintf("⚠️ Cron '%s' failed: %s. %s "+
		"Run log: `hermes cron runs %s`.", jobName, cause, action, jobID)
}

// CronOutputDirDisplay mirrors cron_output_dir_display: the user-facing path of
// a job's saved run output for a given profile home.
func CronOutputDirDisplay(home, jobID string) string {
	return fmt.Sprintf("%s/cron/output/%s/", home, jobID)
}

// GenericFailureNotice mirrors generic_failure_notice: the unclassified
// failure, the cleaned error text plus where to look and what to do.
func GenericFailureNotice(home, jobName, jobID, cleanedError string) string {
	return fmt.Sprintf(
		"⚠️ Cron '%s' failed: %s. "+
			"See the full run with `hermes cron runs %s` (output saved under "+
			"%s); run it again with `hermes cron run %s`, "+
			"edit it with `hermes cron edit %s`, or pause it with `hermes cron pause %s`.",
		jobName, cleanedError, jobID, CronOutputDirDisplay(home, jobID), jobID, jobID, jobID)
}

// ScriptTimeoutNotice mirrors script_timeout_notice.
func ScriptTimeoutNotice(home, jobName, jobID string) string {
	return fmt.Sprintf(
		"⚠️ Cron '%s' failed: its script timed out. No model was invoked. "+
			"Check the script's output under %s or `hermes cron runs %s`, "+
			"then run it again with `hermes cron run %s`.",
		jobName, CronOutputDirDisplay(home, jobID), jobID, jobID)
}

// InactivityNotice mirrors inactivity_notice.
func InactivityNotice(home, jobName, jobID string) string {
	return fmt.Sprintf(
		"⚠️ Cron '%s' failed: the job stalled — it stopped doing anything for too long "+
			"and was cut off. Check what it was doing in the saved output under "+
			"%s (`hermes cron runs %s`), then run it again with "+
			"`hermes cron run %s`.",
		jobName, CronOutputDirDisplay(home, jobID), jobID, jobID)
}

// BlockedConfigNotice mirrors blocked_config_notice: the one-time notice when
// the pre-run configuration check refused to start the job, including the
// trailing-punctuation completion of the caller-supplied reason.
func BlockedConfigNotice(jobName, reason string) string {
	reason = strings.TrimRight(reason, " \t\r\n")
	if reason != "" {
		if last := reason[len(reason)-1]; last != '.' && last != '!' && last != '?' {
			reason += "."
		}
	}
	return fmt.Sprintf(
		"⛔ Cron '%s' did not run: %s Nothing was charged. Hermes will try again at "+
			"the next scheduled time and will not repeat this alert; check with "+
			"`hermes cron doctor`.", jobName, reason)
}
