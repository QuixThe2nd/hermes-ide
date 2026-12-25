package hometasks

import (
	"cmp"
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
	// delivered something; "" means no run did, nil that the ledger does not
	// say: it is an older one, or it has no run of the job left.
	CheckedAt   string  `json:"checked_at"`
	DeliveredAt *string `json:"delivered_at"`
	// SchedulerRanAt is when the scheduler last got through this home's jobs,
	// read before the job itself; "" means it never did, nil that the bridge
	// does not say.
	SchedulerRanAt *string `json:"scheduler_ran_at"`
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

// Fault is one cause that holds now, with the plain-language explanation
// posted to the user.
type Fault struct{ Key, Cause string }

// faultKinds lists every cause in the order in which a display names them:
// what keeps the job from running at all comes before what its runs reported.
// settled says which facts end a cause that no longer holds. A run that went
// wrong is only put right by a later one that went well. A condition, such as a
// paused job, is over once the job can be seen without it. Causes without
// settled say nothing about the job and are over as soon as they are gone.
var faultKinds = []struct {
	key, text string
	settled   func(JobFacts, time.Time) bool
}{
	{FaultJobUnavailable, "could not check its cron job; check the cron store and permissions", nil},
	{faultSetup, "watcher setup failed", nil},
	{FaultJobUnlinked, "its cron job was never linked; recreate the watcher", nil},
	{FaultJobMissing, "its cron job is gone (deleted or lost)", func(j JobFacts, _ time.Time) bool { return j.Exists }},
	{FaultJobPaused, "its cron job is paused", JobFacts.readable},
	{FaultJobDisabled, "its cron job is disabled", JobFacts.readable},
	{FaultJobInterrupt, "its cron job was interrupted mid-run and did not recover", JobFacts.succeededSince},
	{FaultJobDelivery, "its cron job's last delivery failed", JobFacts.deliveredSince},
	{FaultJobError, "its cron job is in an error state", JobFacts.succeededSince},
	{FaultJobFailing, "its cron job is failing and has no scheduled retry", JobFacts.succeededSince},
	{FaultJobCompleted, "its cron job completed, but the task is still open", JobFacts.notCompleted},
	{FaultJobOverdue, "its cron job is overdue — the scheduler has not run it", JobFacts.succeededSince},
}

// maxQuotedError keeps one long error from pushing the other causes out of a
// message.
const maxQuotedError = 400

// faultOf is the fault with its usual wording and the error behind it, if any.
func faultOf(key, quoted string) Fault {
	fault := Fault{Key: key}
	for _, kind := range faultKinds {
		if kind.key == key {
			fault.Cause = kind.text
		}
	}
	if quoted != "" {
		fault.Cause += ": " + truncate(quoted, maxQuotedError, "…")
	}
	return fault
}

// JobFaults returns every cause that keeps one linked job from doing its work
// for an OPEN task, in display order. It is empty for a healthy job — one that
// is running normally or sits inside the scheduler's own retry window (not
// just a future recurrence).
func JobFaults(j JobFacts, now time.Time) (held []Fault) {
	if j.Unavailable {
		return []Fault{faultOf(FaultJobUnavailable, "")}
	}
	add := func(holds bool, key, quoted string) {
		if holds {
			held = append(held, faultOf(key, quoted))
		}
	}
	status, interrupted, running := j.LatestExecutionStatus, j.interrupted(), j.running()
	if !j.Exists {
		if !running {
			held = append(held, j.missing())
		}
		add(interrupted, FaultJobInterrupt, "")
		return held
	}
	// Cron disables paused and terminal jobs, including failed one-shots.
	paused, completed := j.Paused || j.State == "paused", j.State == "completed"
	disabled := !j.Enabled && !paused && !completed
	add(paused, FaultJobPaused, "")
	add(disabled, FaultJobDisabled, "")
	add(interrupted, FaultJobInterrupt, "")
	add(j.LastDeliveryError != "", FaultJobDelivery, j.LastDeliveryError)
	late := j.late(now) && j.attended()
	if _, err := ParseTime(j.NextRunAt); running || (j.SchedulerRetry && err == nil && !late) {
		return held
	}
	failing := j.LastStatus == "error" || j.FailureStreak > 0 || status == "failed"
	if failing {
		add(j.State == "error", FaultJobError, "") // the error is the run's
	} else {
		add(j.State == "error", FaultJobError, j.LastError)
	}
	add(failing, FaultJobFailing, cmp.Or(j.LatestExecutionError, j.LastError))
	add(completed && !failing, FaultJobCompleted, "")
	// Overdue: nothing keeps the scheduler from running it, nothing is running,
	// and next_run_at lags past the grace window.
	add(late && !paused && !disabled && !completed && !j.RunClaimLive && !j.FireClaimLive, FaultJobOverdue, "")
	return held
}

// lateAt is when the scheduler is past being a little behind with the job's
// next run. It is the zero time for a job without one.
func (j JobFacts) lateAt() time.Time {
	next, err := ParseTime(j.NextRunAt)
	if err != nil {
		return time.Time{}
	}
	return next.Add(OverdueGraceSeconds * time.Second)
}

func (j JobFacts) late(now time.Time) bool {
	at := j.lateAt()
	return !at.IsZero() && now.After(at)
}

// attended reports whether the scheduler was there after the job became late,
// so that it passed the job over. Otherwise it may have been down as well, and
// catches up once it runs. A run since then shows that it was up too: every
// run plans the next one.
func (j JobFacts) attended() bool {
	return j.SchedulerRanAt == nil || isAfter(*j.SchedulerRanAt, j.lateAt()) || isAfter(j.LastRunAt, j.lateAt())
}

// missing words what the execution ledger can still tell about a job that is
// gone. It proves a run, not why the job disappeared.
func (j JobFacts) missing() Fault {
	fault := faultOf(FaultJobMissing, "")
	switch j.LatestExecutionStatus {
	case "completed", "ok", "success":
		fault.Cause = "its cron job is gone; its last run succeeded, but the task is still open"
	case "failed", "error":
		fault.Cause = "its cron job is gone and its last run failed"
		if j.LatestExecutionError != "" {
			fault.Cause = "its cron job is gone; last error: " + truncate(j.LatestExecutionError, maxQuotedError, "…")
		}
	}
	return fault
}

func (j JobFacts) interrupted() bool { return j.Interrupted || j.LatestExecutionStatus == "unknown" }

func (j JobFacts) running() bool {
	status := j.LatestExecutionStatus
	return !j.interrupted() && (status == "claimed" || status == "running")
}

func (j JobFacts) readable(time.Time) bool { return !j.Unavailable }

// notCompleted needs more than JobFaults, which passes a completed job over
// while a run is in progress.
func (j JobFacts) notCompleted(time.Time) bool {
	return !j.Unavailable && (j.State != "completed" || !j.running())
}

// succeededSince needs the job itself: what the ledger has on one that is gone
// or cannot be read is undated. The same goes for deliveredSince.
func (j JobFacts) succeededSince(start time.Time) bool {
	status := j.LatestExecutionStatus
	if status == "" {
		status = j.LastStatus
	}
	if !j.Exists || j.SchedulerRetry || (status != "completed" && status != "success" && status != "ok") {
		return false
	}
	// The cron store dates every run; without a date there is only the status.
	return j.LastRunAt == "" || isAfter(j.LastRunAt, start)
}

// A run may succeed and deliver nothing, which proves nothing about delivery.
// Only a run from before the ledger kept delivery outcomes gets the benefit of
// the doubt: with no run left, the last one may just as well have been quiet.
func (j JobFacts) deliveredSince(start time.Time) bool {
	if j.DeliveredAt == nil {
		return j.LatestExecutionStatus != "" && j.succeededSince(start)
	}
	return j.Exists && isAfter(*j.DeliveredAt, start)
}

func isAfter(at string, start time.Time) bool {
	t, err := ParseTime(at)
	return err == nil && t.After(start)
}

// ReminderDue reports whether a reminder post is owed for the task right
// now, which due instance it covers, and whether that post is late (found
// after downtime).
func ReminderDue(t *Task, now time.Time) (due bool, instance time.Time, late bool) {
	if !t.Open() || t.State == StateCreating {
		return false, time.Time{}, false
	}
	slot, owed := t.owedSlot(now)
	return owed, slot, owed && now.Sub(slot) > LateAfterSeconds*time.Second
}

// latestSlot is the last time up to now at which a reminder was to be posted.
func (w Wake) latestSlot(now time.Time) (time.Time, bool) {
	base, err := ParseTime(w.DueAt)
	if w.Kind != WakeDue || err != nil || base.After(now) {
		return time.Time{}, false
	}
	step := w.RepeatEverySeconds
	if step <= 0 {
		return base, true
	}
	// Jump directly to the latest slot, even after long downtime.
	elapsed := now.Unix() - base.Unix()
	if now.Nanosecond() < base.Nanosecond() {
		elapsed--
	}
	return time.Unix(base.Unix()+elapsed/step*step, int64(base.Nanosecond())).UTC(), true
}

// owedSlot is the slot that still has to be posted. The watermark
// (LastPostedFor) makes each exactly-once; after downtime only the latest
// missed one is owed.
func (t *Task) owedSlot(now time.Time) (time.Time, bool) {
	slot, passed := t.Wake.latestSlot(now)
	if !passed {
		return time.Time{}, false
	}
	if last, err := ParseTime(t.LastPostedFor); err != nil || slot.Truncate(time.Second).After(last) {
		return slot, true
	}
	slot, err := ParseTime(t.OwedSlot)
	return slot, err == nil
}

// slotKey names a slot in the record and in its claim.
func slotKey(slot time.Time) string { return slot.UTC().Format(time.RFC3339) }

// setRepeat changes the interval from now on. The slots the new one would
// have had before now were never scheduled, so they count as covered; the
// slot still owed under the old one stays owed.
func (t *Task) setRepeat(seconds int64, now time.Time) {
	if seconds == t.Wake.RepeatEverySeconds {
		return
	}
	if slot, owed := t.owedSlot(now); owed {
		t.OwedSlot = slotKey(slot)
	}
	t.Wake.RepeatEverySeconds = seconds
	if slot, passed := t.Wake.latestSlot(now); passed {
		t.LastPostedFor = slotKey(slot)
	}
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
	if t.Type == TypeWorking {
		deadline = t.stallTime(deadline)
	}
	return !now.Before(deadline)
}

// look is how Discord names a task's state: a label in texts, a tag on forum
// threads. A closed task has no tag.
type look struct{ label, tag string }

var typeLooks = map[string]look{
	TypeReminder: {"reminder set", TagReminder},
	TypeWaiting:  {"waiting", TagWaiting},
	TypeWorking:  {"working", TagWorking},
}

var stateLooks = map[string]look{
	StateNeedsYou: {"needs you", TagNeedsYou},
	StateBroken:   {"broken", TagBroken},
	StateDone:     {"done", ""},
	StateDropped:  {"dropped", ""},
}

// look of a healthy open task depends on its type. A closing task already
// shows its outcome.
func (t *Task) look() look {
	state := cmp.Or(t.PendingClose, t.State)
	if state != StateCreating && state != StateOpen {
		return stateLooks[state]
	}
	if of, known := typeLooks[t.Type]; known {
		return of
	}
	return typeLooks[TypeWaiting]
}

// StateLabel is the short plain-English state phrase used in thread titles
// and text-mode starter messages.
func StateLabel(t *Task) string { return cmp.Or(t.look().label, t.State) }

// StateTag maps a task to its forum tag ("" = no tag for closed tasks).
func StateTag(t *Task) string { return t.look().tag }
