package hometasks

import (
	"testing"
	"time"
)

func causeNamed(t *testing.T, key string) causeCase {
	t.Helper()
	for _, cause := range causeCases {
		if cause.key == key {
			return cause
		}
	}
	t.Fatalf("no cause %s", key)
	return causeCase{}
}

// An unreadable cron store says nothing about a condition found before, so the
// task goes on showing it until the store can be read again.
func TestConditionStaysWhileStoreUnreadable(t *testing.T) {
	unavailable := causeNamed(t, FaultJobUnavailable)
	for _, key := range []string{FaultJobPaused, FaultJobDisabled, FaultJobCompleted, FaultJobMissing} {
		condition := causeNamed(t, key)
		t.Run(key, func(t *testing.T) {
			c := newCauseCheck(t)
			c.check("found", factsWith(condition), 1, condition)
			c.check("unreadable", factsWith(unavailable), 2, unavailable, condition)
			c.lastPing("unreadable", unavailable)
			c.check("still unreadable", factsWith(unavailable), 2, unavailable, condition)
			c.check("readable, unchanged", factsWith(condition), 2, condition)
			c.check("unreadable again", factsWith(unavailable), 2, unavailable, condition)
			c.check("readable, over", healthyBefore(), 2)
		})
		t.Run(key+" is over", func(t *testing.T) {
			// Once readable facts end it, it does not come back with the next
			// failed read, though another cause keeps the incident open.
			failing := causeNamed(t, FaultJobFailing)
			c := newCauseCheck(t)
			c.check("found", factsWith(condition), 1, condition)
			c.check("over, but failing", factsWith(failing), 2, failing)
			c.check("unreadable", factsWith(unavailable), 3, unavailable, failing)
		})
	}
}

// What a good run put right stays so while the next run is in progress.
func TestSettledCauseStaysSettled(t *testing.T) {
	paused, failing := causeNamed(t, FaultJobPaused), causeNamed(t, FaultJobFailing)
	c := newCauseCheck(t)
	c.check("both", factsWith(paused, failing), 1, paused, failing)
	good := with(jobAt("completed", c.e.Now.Add(time.Second)), paused.hold)
	c.check("a good run while paused", good, 1, paused)
	c.check("the next one is running", with(good, func(j *JobFacts) { j.LatestExecutionStatus = "running" }), 1, paused)
	c.check("unreadable", factsWith(causeNamed(t, FaultJobUnavailable)), 2, causeNamed(t, FaultJobUnavailable), paused)
	c.check("resumed", with(good, func(j *JobFacts) { j.Paused, j.Enabled = false, true }), 2)
}

// A run in progress hides a completed job, but does not make it recurring.
func TestCompletedStaysDuringRun(t *testing.T) {
	completed, undelivered := causeNamed(t, FaultJobCompleted), causeNamed(t, FaultJobDelivery)
	c := newCauseCheck(t)
	both := factsWith(completed, undelivered)
	c.check("both", both, 1, completed, undelivered)
	c.check("running once more", with(both, func(j *JobFacts) { j.LatestExecutionStatus = "running" }), 1, completed, undelivered)
}

// A record from a build that kept only the shown text takes part as well.
func TestOlderConditionStaysWhileStoreUnreadable(t *testing.T) {
	paused, unavailable := causeNamed(t, FaultJobPaused), causeNamed(t, FaultJobUnavailable)
	c := newCauseCheck(t)
	c.check("paused", factsWith(paused), 1, paused)
	editTask(t, c.e, c.taskID, func(task *Task) { task.FaultCauses = nil })
	c.check("unreadable", factsWith(unavailable), 2, unavailable, paused)
	c.check("resumed", healthyBefore(), 2)
}
