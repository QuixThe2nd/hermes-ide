package hometasks

import (
	"fmt"
	"testing"
	"time"
)

// jobAt is a healthy linked job whose latest run ended with status at ran.
func jobAt(status string, ran time.Time) JobFacts {
	j := healthyJob()
	j.LatestExecutionStatus = status
	j.LastStatus = map[string]string{"completed": "ok", "failed": "error"}[status]
	if !ran.IsZero() {
		j.LastRunAt = ran.Format(time.RFC3339Nano)
	}
	return j
}

func with(j JobFacts, change func(*JobFacts)) JobFacts {
	change(&j)
	return j
}

// Each step is one check, a minute apart: the job's facts, whether the task
// then shows as broken, and how many incident pings it has had in all.
func TestIncidentRecovery(t *testing.T) {
	at := func(step int) time.Time { return testNow.Add(time.Duration(step) * time.Minute) }
	old := jobAt("completed", testNow.Add(-24*time.Hour))
	never := jobAt("", time.Time{})
	fresh := func(step int) JobFacts { return jobAt("completed", at(step)) }
	paused := with(old, func(j *JobFacts) { j.Paused = true })
	disabled := with(old, func(j *JobFacts) { j.Enabled = false })
	failing := jobAt("failed", testNow.Add(-time.Hour))
	overdue := with(old, func(j *JobFacts) { j.NextRunAt = past(1) })
	undelivered := with(old, func(j *JobFacts) { j.LastDeliveryError = "404" })
	running := with(old, func(j *JobFacts) { j.LatestExecutionStatus = "running" })
	silent := func(j JobFacts, delivered string) JobFacts { j.DeliveredAt = &delivered; return j }
	pruned := func(j JobFacts) JobFacts { j.LatestExecutionStatus = ""; return j }
	delivered := func(step int) JobFacts { return silent(fresh(step), at(step).Format(time.RFC3339Nano)) }
	type step struct {
		job    JobFacts
		broken bool
		pings  int
	}
	cases := map[string][]step{
		"paused and resumed":   {{paused, true, 1}, {old, false, 1}, {paused, true, 2}, {never, false, 2}},
		"disabled, re-enabled": {{disabled, true, 1}, {old, false, 1}, {disabled, true, 2}},
		"unreadable store":     {{JobFacts{Unavailable: true}, true, 1}, {old, false, 1}},
		"missing, restored":    {{JobFacts{}, true, 1}, {old, false, 1}},
		"completed, rescheduled": {
			{with(old, func(j *JobFacts) { j.State = "completed" }), true, 1}, {old, false, 1}},
		"resumed into a run": {{paused, true, 1}, {running, false, 1}, {paused, true, 2}},
		"missing while a run ends": {
			{JobFacts{}, true, 1}, {JobFacts{LatestExecutionStatus: "running"}, true, 1}, {JobFacts{}, true, 1}},

		"failing, rescheduled": {{failing, true, 1}, {never, true, 1}, {old, true, 1}, {fresh(4), false, 1}, {failing, true, 2}},
		"error state": {
			{with(old, func(j *JobFacts) { j.State = "error" }), true, 1}, {old, true, 1}, {fresh(3), false, 1}},
		"interrupted": {
			{jobAt("unknown", time.Time{}), true, 1}, {never, true, 1}, {old, true, 1}, {fresh(4), false, 1}},
		"overdue":          {{overdue, true, 1}, {old, true, 1}, {overdue, true, 1}, {running, true, 1}, {fresh(5), false, 1}},
		"delivery failure": {{undelivered, true, 1}, {old, true, 1}, {undelivered, true, 1}, {fresh(4), false, 1}},
		"delivery failure, then silent runs": {
			{undelivered, true, 1}, {silent(fresh(2), ""), true, 1}, {silent(fresh(3), past(2)), true, 1},
			{silent(fresh(5), at(4).Format(time.RFC3339Nano)), false, 1}},
		// The ledger drops the runs of a job once enough other runs are newer.
		"delivery failure, then no runs left": {
			{undelivered, true, 1}, {silent(fresh(2), ""), true, 1}, {pruned(fresh(2)), true, 1},
			{silent(fresh(4), ""), true, 1}, {pruned(fresh(5)), true, 1}, {delivered(6), false, 1},
			{pruned(fresh(6)), false, 1}, {undelivered, true, 2}},
		"delivery failure, no runs left, older ledger": {
			{undelivered, true, 1}, {pruned(fresh(2)), true, 1}, {fresh(3), false, 1}},
		"failing, then no runs left": {{failing, true, 1}, {pruned(old), true, 1}, {pruned(fresh(3)), false, 1}},

		"paused after failing": {
			{failing, true, 1}, {paused, true, 2}, {old, true, 2}, {paused, true, 2}, {failing, true, 2}, {fresh(6), false, 2}},
		"failing after paused": {{paused, true, 1}, {failing, true, 2}, {old, true, 2}, {fresh(4), false, 2}},
		"failing and undelivered": {
			{failing, true, 1}, {undelivered, true, 2}, {silent(fresh(3), past(2)), true, 2},
			{silent(fresh(4), at(4).Format(time.RFC3339Nano)), false, 2}},
	}
	for name, steps := range cases {
		t.Run(name, func(t *testing.T) {
			f := newFakeDiscord(t, "g")
			f.addChannel("c", ChannelKindForum)
			e := testEnv(t, f, "c", ChannelKindForum)
			in := baseCreate()
			in.Wake = Wake{Kind: WakeExistingJob, JobID: "j"}
			task := createOK(t, e, in).Task
			for i, s := range steps {
				e.Now = at(i + 1)
				tickOK(t, e, map[string]JobFacts{"j": s.job})
				got := fmt.Sprint(loadTask(t, e.Home, task.ID).State == StateBroken, len(f.messages(task.ThreadID))-1)
				if want := fmt.Sprint(s.broken, s.pings); got != want {
					t.Errorf("check %d: broken and pings = %s, want %s", i+1, got, want)
				}
			}
		})
	}
}
