package hometasks

import (
	"time"
)

// JobFacts is the health snapshot of one linked cron job, gathered by the
// Python bridge from cron/jobs.py + cron/executions.py (which own the claim
// TTLs and the store). Go owns the decision over these facts; Python owns
// only their collection.
type JobFacts struct {
	Unavailable       bool   `json:"unavailable"`
	Exists            bool   `json:"exists"`
	Enabled           bool   `json:"enabled"`
	Paused            bool   `json:"paused"`
	State             string `json:"state"` // scheduled|paused|completed|error
	Kind              string `json:"kind"`  // schedule kind: once|interval|cron
	LastStatus        string `json:"last_status"`
	LastError         string `json:"last_error"`
	LastDeliveryError string `json:"last_delivery_error"`
	Delivery          string `json:"delivery"`
	FailureStreak     int    `json:"failure_streak"`
	NextRunAt         string `json:"next_run_at"`
	LastRunAt         string `json:"last_run_at"`
	// Claim liveness is computed Python-side, where the TTL constants live.
	RunClaimLive  bool `json:"run_claim_live"`
	FireClaimLive bool `json:"fire_claim_live"`
	// Interrupted marks a job whose run/fire claim went stale mid-run
	// (crashed worker) — the scheduler cannot see it anymore.
	Interrupted           bool   `json:"interrupted"`
	SchedulerRetry        bool   `json:"scheduler_retry"`
	LatestExecutionStatus string `json:"latest_execution_status"`
	LatestExecutionError  string `json:"latest_execution_error"`
	// CheckedAt is when these facts were read. DeliveredAt is when a run last
	// delivered something; nil means no delivery outcome was recorded.
	CheckedAt   string  `json:"checked_at"`
	DeliveredAt *string `json:"delivered_at"`
}

// Fault keys — stable identifiers so the same fault never re-pings until it
// recovered, and a different fault always does.
const (
	FaultJobUnavailable = "job_unavailable"
	FaultJobMissing     = "job_missing"
	FaultJobUnlinked    = "job_unlinked"
	FaultJobDisabled    = "job_disabled"
	FaultJobPaused      = "job_paused"
	FaultJobCompleted   = "job_completed"
	FaultJobError       = "job_error"
	FaultJobFailing     = "job_failing"
	FaultJobDelivery    = "job_delivery_failed"
	FaultJobOverdue     = "job_overdue"
	FaultJobInterrupt   = "job_interrupted"
)

// JobFault classifies one linked job's health for an OPEN task. It returns
// ("", "") for a healthy job — one that is running normally or sits inside
// the scheduler's own retry window (not just a future recurrence).
// The cause strings are the plain-language explanations posted to the user.
func JobFault(j JobFacts, now time.Time) (key, cause string) {
	if j.Unavailable {
		return FaultJobUnavailable, "could not check its cron job; check the cron store and permissions"
	}
	if j.Interrupted || j.LatestExecutionStatus == "unknown" {
		return FaultJobInterrupt, "its cron job was interrupted mid-run and did not recover"
	}
	running := j.LatestExecutionStatus == "claimed" || j.LatestExecutionStatus == "running"
	if !j.Exists {
		// The execution ledger proves a run, not why the job disappeared.
		switch j.LatestExecutionStatus {
		case "completed", "ok", "success":
			return FaultJobMissing, "its cron job is gone; its last run succeeded, but the task is still open"
		case "claimed", "running":
			return "", ""
		case "failed", "error":
			cause := "its cron job is gone and its last run failed"
			if j.LatestExecutionError != "" {
				cause = "its cron job is gone; last error: " + j.LatestExecutionError
			}
			return FaultJobMissing, cause
		}
		return FaultJobMissing, "its cron job is gone (deleted or lost)"
	}
	if j.Paused || j.State == "paused" {
		return FaultJobPaused, "its cron job is paused"
	}
	// Cron disables terminal jobs, including failed one-shots.
	completed := j.State == "completed"
	if !j.Enabled && !completed {
		return FaultJobDisabled, "its cron job is disabled"
	}
	if j.LastDeliveryError != "" {
		return FaultJobDelivery, "its cron job's last delivery failed: " + j.LastDeliveryError
	}
	next, nextErr := ParseTime(j.NextRunAt)
	if running || (j.SchedulerRetry && nextErr == nil && now.Sub(next) <= OverdueGraceSeconds*time.Second) {
		return "", ""
	}
	if j.State == "error" {
		cause := "its cron job is in an error state"
		if j.LastError != "" {
			cause += ": " + j.LastError
		}
		return FaultJobError, cause
	}
	if j.LastStatus == "error" || j.FailureStreak > 0 || j.LatestExecutionStatus == "failed" {
		cause := "its cron job is failing and has no scheduled retry"
		if j.LatestExecutionError != "" {
			cause += ": " + j.LatestExecutionError
		} else if j.LastError != "" {
			cause += ": " + j.LastError
		}
		return FaultJobFailing, cause
	}
	if completed {
		return FaultJobCompleted, "its cron job completed, but the task is still open"
	}
	// Overdue: enabled, unpaused, nothing running, and next_run_at lags
	// past the grace window — the scheduler should have fired it by now.
	if nextErr == nil && !j.RunClaimLive && !j.FireClaimLive &&
		now.Sub(next) > OverdueGraceSeconds*time.Second {
		return FaultJobOverdue, "its cron job is overdue — the scheduler has not run it"
	}
	return "", ""
}

// faultRecovery says what ends an incident with a given cause. Causes not
// listed are conditions, such as a paused job: they end once they are gone.
// A run that went wrong is only put right by a later one that went well.
var faultRecovery = map[string]func(JobFacts, time.Time) bool{
	FaultJobError:     JobFacts.succeededSince,
	FaultJobFailing:   JobFacts.succeededSince,
	FaultJobInterrupt: JobFacts.succeededSince,
	FaultJobOverdue:   JobFacts.succeededSince,
	FaultJobDelivery:  JobFacts.deliveredSince,
}

func (j JobFacts) succeededSince(start time.Time) bool {
	status := j.LatestExecutionStatus
	if status == "" {
		status = j.LastStatus
	}
	if j.SchedulerRetry || (status != "completed" && status != "success" && status != "ok") {
		return false
	}
	// The cron store dates every run; without a date there is only the status.
	return j.LastRunAt == "" || isAfter(j.LastRunAt, start)
}

// A run may succeed and deliver nothing, which proves nothing about delivery.
func (j JobFacts) deliveredSince(start time.Time) bool {
	if j.DeliveredAt == nil {
		return j.succeededSince(start)
	}
	return isAfter(*j.DeliveredAt, start)
}

func isAfter(at string, start time.Time) bool {
	t, err := ParseTime(at)
	return err == nil && t.After(start)
}

// ReminderDue reports whether a reminder post is owed for the task right
// now, which due instance it covers, and whether that post is late (found
// after downtime). The watermark (LastPostedFor) makes each instance
// exactly-once; a repeating due time owes only the latest missed instance.
func ReminderDue(t *Task, now time.Time) (due bool, instance time.Time, late bool) {
	if t.Wake.Kind != WakeDue || !t.Open() || t.State == StateCreating {
		return false, time.Time{}, false
	}
	base, err := ParseTime(t.Wake.DueAt)
	if err != nil || base.After(now) {
		return false, time.Time{}, false
	}
	instance = base
	if step := t.Wake.RepeatEverySeconds; step > 0 {
		// Jump directly to the latest slot, even after long downtime.
		elapsed := now.Unix() - base.Unix()
		if now.Nanosecond() < base.Nanosecond() {
			elapsed--
		}
		instance = time.Unix(base.Unix()+elapsed/step*step, int64(base.Nanosecond())).UTC()
		if last, err := ParseTime(t.LastPostedFor); err == nil && !instance.After(last) {
			return false, time.Time{}, false
		}
	} else if t.LastPostedFor != "" {
		return false, time.Time{}, false // one-shot already posted
	}
	return true, instance, now.Sub(instance) > LateAfterSeconds*time.Second
}

// CheckByDue reports whether the check-by wake has passed without the user
// having been told yet.
func CheckByDue(t *Task, now time.Time) bool {
	if t.Wake.Kind != WakeCheckBy || !t.Open() || t.CheckByPinged {
		return false
	}
	if t.State == StateCreating {
		return false
	}
	deadline, err := ParseTime(t.Wake.CheckBy)
	if err != nil {
		return false
	}
	return !now.Before(deadline)
}

// StateLabel is the short plain-English state phrase used in thread titles
// and text-mode starter messages.
func StateLabel(t *Task) string {
	switch t.State {
	case StateCreating, StateOpen:
		if t.Type == TypeReminder {
			return "reminder set"
		}
		return "waiting"
	case StateNeedsYou:
		return "needs you"
	case StateBroken:
		return "broken"
	case StateDone:
		return "done"
	case StateDropped:
		return "dropped"
	}
	return t.State
}

// StateTag maps a task to its forum tag ("" = no tag for closed tasks).
func StateTag(t *Task) string {
	switch t.State {
	case StateCreating, StateOpen:
		if t.Type == TypeReminder {
			return TagReminder
		}
		return TagWaiting
	case StateNeedsYou:
		return TagNeedsYou
	case StateBroken:
		return TagBroken
	}
	return ""
}
