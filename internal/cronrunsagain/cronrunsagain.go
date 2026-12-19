// Package cronrunsagain is the canonical Go twin of the cron failure-notice
// retry-wording decision: whether a job fires again after the run the notice
// reports, so a one-shot job (or a finite repeat budget already spent) never
// reads "it will run again at its next scheduled time".
//
// The Python twin (cron/scheduler_failure_copy.py) is what the scheduler
// executes (deployments — pip, docker — carry no Go toolchain, the same
// arrangement as every other internal/* twin); this package is the executable
// reference. The Python contract test
// (tests/cron/test_failure_notice_go_twins.py) pipes every shared-table
// record (testdata/cases.json) through cmd/cronrunsagain and asserts the
// Python twin renders the identical decision, and the Go tests run the same
// table as a second cross-check.
//
// Contract (shared byte-for-byte with the Python twin), evaluated on the job
// state AFTER the run was booked (repeat.completed already bumped):
//
//   - A "once" schedule never runs again: it is a one-shot by definition,
//     whatever the repeat fields say.
//   - A finite repeat budget that is spent (completed >= times) never runs
//     again, whatever the schedule kind.
//   - Everything else — recurring kinds ("cron", "interval"), unknown or
//     missing kinds with an infinite budget — runs again.
//   - Output shape is fixed: runs_again is always present. Consumers compare
//     whole decisions.
package cronrunsagain

// Input is everything the decision is allowed to know, read from the job
// AFTER mark_job_run booked the run the notice reports.
type Input struct {
	// ScheduleKind is the job's schedule.kind: "once", "interval", "cron"
	// ("" when the job is malformed).
	ScheduleKind string `json:"schedule_kind"`
	// HasTimes is true when repeat.times is set: a finite run budget.
	HasTimes bool `json:"has_times"`
	// Times is the finite budget (ignored when HasTimes is false).
	Times int `json:"times"`
	// Completed is repeat.completed after this run was booked.
	Completed int `json:"completed"`
}

// Decision is the retry-wording verdict for one notice.
type Decision struct {
	// RunsAgain is false only when the job has no further scheduled fire:
	// a one-shot, or a finite repeat budget already spent.
	RunsAgain bool `json:"runs_again"`
}

// Decide renders the retry-wording verdict for one notice.
func Decide(in Input) Decision {
	if in.ScheduleKind == "once" {
		return Decision{}
	}
	if in.HasTimes && in.Completed >= in.Times {
		return Decision{}
	}
	return Decision{RunsAgain: true}
}
