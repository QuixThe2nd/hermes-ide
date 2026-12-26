package hometasks

import (
	"fmt"
	"testing"
	"time"
)

// Each step is one check: when it runs, in minutes after testNow, and the
// job's facts then. pings is how often the owner has been told in all.
func TestOverdueNeedsASchedulerThatHadItsChance(t *testing.T) {
	at := func(minutes int) string {
		return testNow.Add(time.Duration(minutes) * time.Minute).Format(time.RFC3339Nano)
	}
	// job was due at next; the scheduler last got through a pass at ran.
	job := func(next, ran int) JobFacts {
		return with(jobAt("completed", testNow.Add(-24*time.Hour)), func(j *JobFacts) {
			seen := at(ran)
			j.NextRunAt, j.SchedulerRanAt = at(next), &seen
		})
	}
	unknown := func(next int) JobFacts {
		return with(job(next, 0), func(j *JobFacts) { j.SchedulerRanAt = new(string) })
	}
	retry := func(next, ran int) JobFacts {
		return with(job(next, ran), func(j *JobFacts) {
			j.SchedulerRetry, j.LastStatus, j.LatestExecutionStatus = true, "error", "failed"
		})
	}
	type step struct {
		minute int
		job    JobFacts
		pings  int
	}
	// waiting is a job due at next that a scheduler which never runs leaves alone.
	waiting := func(from, checks, next int) (steps []step) {
		for i := range checks {
			steps = append(steps, step{from + i, unknown(next), 0})
		}
		return steps
	}
	for name, steps := range map[string][]step{
		"caught up after downtime":       {{0, job(-40, -41), 0}, {1, job(20, 0), 0}},
		"down since just after the slot": {{0, job(-40, -39), 0}, {1, job(20, 0), 0}},
		"passed over after downtime":     {{0, job(-40, -41), 0}, {1, job(-40, 0), 1}, {2, job(-40, 1), 1}},
		"passed over while running":      {{0, job(-15, -1), 0}, {1, job(-15, 1), 1}},
		"ran since, slot still stands": {
			{0, with(unknown(-40), func(j *JobFacts) { j.LastRunAt = at(-1) }), 1}},
		"retry caught up after downtime":   {{0, retry(-40, -41), 0}, {1, retry(20, 0), 0}},
		"retry passed over after downtime": {{0, retry(-40, -41), 0}, {1, retry(-40, 0), 1}},

		"scheduler never runs": append(waiting(0, overdueChecks-1, -40),
			step{overdueChecks, unknown(-40), 1}, step{overdueChecks + 1, unknown(-40), 1}),
		// Restarts do not start the wait over, so they cannot hide the job.
		"scheduler never runs, gateway restarts": append(waiting(0, overdueChecks-1, -40), step{90, unknown(-40), 1}),
		// Checks of an earlier slot say nothing about this one.
		"down over the next slot too": append(append(waiting(0, overdueChecks-1, -40),
			waiting(180, overdueChecks-1, 120)...), step{190, unknown(120), 1}),
		"on time in between": append(append(append(waiting(0, overdueChecks-1, -40), step{10, job(20, 9), 0}),
			waiting(11, overdueChecks-1, -40)...), step{20, unknown(-40), 1}),
	} {
		t.Run(name, func(t *testing.T) {
			f, e := legacyEnv(t)
			in := baseCreate()
			in.Wake = Wake{Kind: WakeExistingJob, JobID: "j"}
			task := createOK(t, e, in).Task
			for i, s := range steps {
				e.Now = testNow.Add(time.Duration(s.minute) * time.Minute)
				s.job.CheckedAt = at(s.minute)
				tickOK(t, e, map[string]JobFacts{"j": s.job})
				got := fmt.Sprint(loadTask(t, e.Home, task.ID).State == StateBroken, incidentPings(f, task.ThreadID))
				if want := fmt.Sprint(s.pings > 0, s.pings); got != want {
					t.Fatalf("check %d: broken and pings = %s, want %s", i+1, got, want)
				}
			}
		})
	}
}

// The wait is over once, not only for the check that ended it.
func TestOverduePingIsRetriedAfterTheWait(t *testing.T) {
	f, e := legacyEnv(t)
	in := baseCreate()
	in.Wake = Wake{Kind: WakeExistingJob, JobID: "j"}
	task := createOK(t, e, in).Task
	for check := 1; check <= overdueChecks+1; check++ {
		e.Now = testNow.Add(time.Duration(check) * time.Minute)
		job := healthyJob()
		job.NextRunAt, job.SchedulerRanAt, job.CheckedAt = past(1), new(string), e.Now.Format(time.RFC3339Nano)
		if check == overdueChecks {
			f.FailPosts = 1
		}
		if _, err := Tick(e, map[string]JobFacts{"j": job}); err != nil {
			t.Fatal(err)
		}
		if got, want := incidentPings(f, task.ThreadID), max(0, check-overdueChecks); got != want {
			t.Fatalf("check %d: %d pings, want %d", check, got, want)
		}
	}
}
