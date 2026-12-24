package hometasks

import (
	"strings"
	"testing"
	"time"
)

// A cause that only a later run can put right stays on display next to the
// ones found now, and is not pinged again for it.
func TestUnsettledCausesStayListed(t *testing.T) {
	kinds := map[string]causeCase{}
	for _, cause := range causeCases {
		kinds[cause.key] = cause
	}
	paused, failing := kinds[FaultJobPaused], kinds[FaultJobFailing]
	missing, unavailable := kinds[FaultJobMissing], kinds[FaultJobUnavailable]
	interrupted, overdue := kinds[FaultJobInterrupt], kinds[FaultJobOverdue]
	undelivered := kinds[FaultJobDelivery]

	inOrder := func(t *testing.T, c *causeCheck, step string, shown ...causeCase) {
		t.Helper()
		rest := c.f.messages(c.thread)[0].Content
		for _, cause := range shown {
			_, after, found := strings.Cut(rest, cause.says)
			if !found || strings.Contains(after, cause.says) {
				t.Errorf("%s: %s is not shown once and in order", step, cause.key)
			}
			rest = after
		}
	}

	t.Run("paused after a failed delivery", func(t *testing.T) {
		c := newCauseCheck(t)
		c.check("delivery fails", factsWith(undelivered), 1, undelivered)
		quiet := c.ranAt(past(30))
		c.check("a run with nothing to deliver", quiet, 1, undelivered)
		c.check("paused", with(quiet, paused.hold), 2, paused, undelivered)
		inOrder(t, c, "paused", paused, undelivered)
		c.lastPing("paused", paused)
		c.check("resumed", quiet, 2, undelivered)
		c.check("paused once more", with(quiet, paused.hold), 2, paused, undelivered)
		delivered := c.ranAt(c.e.Now.Add(time.Second).Format(time.RFC3339Nano))
		c.check("delivered while paused", with(delivered, paused.hold), 2, paused)
		c.check("resumed for good", delivered, 2)
	})

	t.Run("while the job cannot be seen", func(t *testing.T) {
		c := newCauseCheck(t)
		c.check("both", factsWith(undelivered, failing), 1, undelivered, failing)
		c.check("unavailable", factsWith(unavailable), 2, unavailable, undelivered, failing)
		inOrder(t, c, "unavailable", unavailable, undelivered, failing)
		// The ledger dates nothing, so it does not show that this run came later.
		gone := with(factsWith(missing), func(j *JobFacts) { j.LatestExecutionStatus = "completed" })
		c.check("missing", gone, 3, missing, undelivered, failing)
		inOrder(t, c, "missing", missing, undelivered, failing)
		c.check("back and running well", c.ranAt(c.e.Now.Add(time.Second).Format(time.RFC3339Nano)), 3)
	})

	t.Run("ahead of the cause found now", func(t *testing.T) {
		c := newCauseCheck(t)
		c.check("interrupted", factsWith(interrupted), 1, interrupted)
		c.check("overdue", factsWith(overdue), 2, interrupted, overdue)
		inOrder(t, c, "overdue", interrupted, overdue)
		c.lastPing("overdue", overdue)
	})
}
