package hometasks

import (
	"net/http"
	"strings"
	"testing"
	"time"
)

// What settles a cause: its absence, a later good run, or a later delivery.
const (
	byAbsence = iota
	byRun
	byDelivery
)

type causeCase struct {
	key     string
	says    string
	settled int
	hold    func(*JobFacts)
	// never names the causes that cannot hold at the same time, because cron
	// keeps both in one field or because one of them rules the other out.
	never string
}

var causeCases = []causeCase{
	{FaultJobUnavailable, "could not check", byAbsence, func(j *JobFacts) { *j = JobFacts{Unavailable: true} },
		"job_missing job_paused job_disabled job_interrupted job_delivery_failed job_error job_failing job_completed job_overdue"},
	{FaultJobMissing, "is gone", byAbsence, func(j *JobFacts) { *j = JobFacts{Interrupted: j.Interrupted} },
		"job_paused job_disabled job_delivery_failed job_error job_failing job_completed job_overdue"},
	{FaultJobPaused, "is paused", byAbsence, func(j *JobFacts) { j.Paused, j.Enabled = true, false },
		"job_disabled job_error job_completed job_overdue"},
	{FaultJobDisabled, "is disabled", byAbsence, func(j *JobFacts) { j.Enabled = false },
		"job_completed job_overdue"},
	{FaultJobInterrupt, "interrupted mid-run", byRun, func(j *JobFacts) { j.Interrupted = true }, ""},
	{FaultJobDelivery, "delivery failed: 403", byDelivery, func(j *JobFacts) { j.LastDeliveryError = "403" }, ""},
	{FaultJobError, "error state", byRun, func(j *JobFacts) { j.State = "error" }, "job_completed job_overdue"},
	{FaultJobFailing, "failing and has no scheduled retry: boom", byRun,
		func(j *JobFacts) { j.LastStatus, j.FailureStreak, j.LastError = "error", 1, "boom" }, "job_completed"},
	{FaultJobCompleted, "completed, but", byAbsence, func(j *JobFacts) { j.State = "completed" }, "job_overdue"},
	{FaultJobOverdue, "is overdue", byRun, func(j *JobFacts) { j.NextRunAt = past(1) }, ""},
}

func (a causeCase) excludes(b causeCase) bool {
	return strings.Contains(a.never, b.key) || strings.Contains(b.never, a.key)
}

// besides is the cause if it stays on display once only other holds: it takes
// more than its absence to settle it, or an unreadable job hides whether it is
// absent.
func (a causeCase) besides(other causeCase) []causeCase {
	if a.settled == byAbsence && other.key != FaultJobUnavailable {
		return nil
	}
	return []causeCase{a}
}

// causeCheck runs one check a minute and compares what the user can see.
type causeCheck struct {
	t      *testing.T
	f      *fakeDiscord
	e      *Env
	taskID string
	thread string
}

func newCauseCheck(t *testing.T) *causeCheck {
	f, e := legacyEnv(t)
	in := baseCreate()
	in.Wake = Wake{Kind: WakeExistingJob, JobID: "j"}
	task := createOK(t, e, in).Task
	return &causeCheck{t, f, e, task.ID, task.ThreadID}
}

func (c *causeCheck) check(step string, j JobFacts, pings int, shown ...causeCase) {
	c.t.Helper()
	c.e.Now = c.e.Now.Add(time.Minute)
	j.CheckedAt = c.e.Now.Format(time.RFC3339Nano)
	tickOK(c.t, c.e, map[string]JobFacts{"j": j})
	task := loadTask(c.t, c.e.Home, c.taskID)
	if (task.State == StateBroken) != (len(shown) > 0) {
		c.t.Errorf("%s: state %s, want broken = %v", step, task.State, len(shown) > 0)
	}
	if got := incidentPings(c.f, c.thread); got != pings {
		c.t.Errorf("%s: %d pings, want %d", step, got, pings)
	}
	c.names(step+": display", c.f.messages(c.thread)[0].Content, shown...)
	if problems := shows(c.f, c.e, task); problems != nil {
		c.t.Errorf("%s: %v", step, problems)
	}
}

// names checks that text gives exactly these causes.
func (c *causeCheck) names(step, text string, want ...causeCase) {
	c.t.Helper()
	for _, cause := range causeCases {
		wanted := false
		for _, w := range want {
			wanted = wanted || w.key == cause.key
		}
		if strings.Contains(text, cause.says) != wanted {
			c.t.Errorf("%s: names %s = %v, want %v:\n%s", step, cause.key, !wanted, wanted, text)
		}
	}
}

func (c *causeCheck) lastPing(step string, want ...causeCase) {
	c.t.Helper()
	posted := c.f.messages(c.thread)
	c.names(step+": last ping", posted[len(posted)-1].Content, want...)
}

func (c *causeCheck) ranAt(delivered string) JobFacts {
	return with(jobAt("completed", c.e.Now.Add(time.Second)), func(j *JobFacts) { j.DeliveredAt = &delivered })
}

// recover ends the incident of a and b one kind of proof at a time. The gone
// conditions leave the display at once, the rest stay until they are settled.
func (c *causeCheck) recover(pings int, a, b causeCase) {
	c.t.Helper()
	open := func(settledSoFar int) (left []causeCase) {
		for _, cause := range []causeCase{a, b} {
			if cause.settled > settledSoFar {
				left = append(left, cause)
			}
		}
		return left
	}
	c.check("causes gone", healthyBefore(), pings, open(byAbsence)...)
	c.check("good run, nothing delivered", c.ranAt(past(30)), pings, open(byRun)...)
	c.check("no runs left", with(c.ranAt(""), func(j *JobFacts) { j.LatestExecutionStatus, j.DeliveredAt = "", nil }),
		pings, open(byRun)...)
	c.check("good run, delivered", c.ranAt(c.e.Now.Add(time.Second).Format(time.RFC3339Nano)), pings)
	// A new incident pings again.
	c.check("back again", factsWith(a), pings+1, a)
}

// healthyBefore is a job whose last good run is older than any incident here.
func healthyBefore() JobFacts { return jobAt("completed", testNow.Add(-24*time.Hour)) }

func factsWith(causes ...causeCase) JobFacts {
	j := healthyBefore()
	for _, cause := range causes {
		cause.hold(&j)
	}
	return j
}

// Two causes in one incident, whichever comes first: each is shown until it is
// gone or settled and pinged once, and both must be settled to end the incident.
func TestEveryPairOfCauses(t *testing.T) {
	for i, a := range causeCases {
		for k, b := range causeCases {
			if i == k {
				continue
			}
			t.Run(a.key+" then "+b.key, func(t *testing.T) {
				c := newCauseCheck(t)
				both, shown := factsWith(b), append(a.besides(b), b)
				if !a.excludes(b) {
					// Missing replaces the facts, so it has to be set last.
					both, shown = factsWith(a, b), []causeCase{a, b}
					if a.key == FaultJobMissing {
						both = factsWith(b, a)
					}
				}
				c.check("first", factsWith(a), 1, a)
				c.lastPing("first", a)
				c.check("second", both, 2, shown...)
				c.lastPing("second", b)
				c.check("still", both, 2, shown...)
				c.check("first alone again", factsWith(a), 2, append(b.besides(a), a)...)
				c.check("both again", both, 2, shown...)
				c.recover(2, a, b)
			})
			if i < k && !a.excludes(b) {
				t.Run(a.key+" with "+b.key, func(t *testing.T) {
					both := factsWith(a, b)
					if a.key == FaultJobMissing {
						both = factsWith(b, a)
					}
					c := newCauseCheck(t)
					c.check("together", both, 1, a, b)
					c.lastPing("together", a, b)
					c.check("still", both, 1, a, b)
					c.recover(1, a, b)
				})
			}
		}
	}
}

// Every cause keeps its own proof of delivery inside a shared ping.
func TestSharedPingLostReply(t *testing.T) {
	c := newCauseCheck(t)
	paused, undelivered, failing := causeCases[2], causeCases[5], causeCases[7]
	c.f.EatPostResponse = true
	if result, err := Tick(c.e, map[string]JobFacts{"j": factsWith(undelivered, failing)}); err != nil || len(result.Errors) == 0 {
		t.Fatalf("expected a lost reply: %+v, %v", result, err)
	}
	c.f.EatPostResponse = false
	restartSender(t, c.f, c.e, loadTask(t, c.e.Home, c.taskID))
	c.check("failing alone", factsWith(failing), 1, undelivered, failing) // no delivery since
	restartSender(t, c.f, c.e, loadTask(t, c.e.Home, c.taskID))
	c.check("all three", factsWith(paused, undelivered, failing), 2, paused, undelivered, failing)
	c.lastPing("all three", paused)
}

// A refused shared ping is still owed for every cause in it.
func TestSharedPingRefused(t *testing.T) {
	c := newCauseCheck(t)
	undelivered, failing := causeCases[5], causeCases[7]
	c.f.Before = func(w http.ResponseWriter, method, path string, _ []byte) bool {
		refuse := method == "POST" && strings.HasSuffix(path, "/channels/"+c.thread+"/messages")
		if refuse {
			writeJSON(w, http.StatusInternalServerError, map[string]any{"message": "down"})
		}
		return refuse
	}
	if result, err := Tick(c.e, map[string]JobFacts{"j": factsWith(undelivered, failing)}); err != nil || len(result.Errors) == 0 {
		t.Fatalf("expected a refused ping: %+v, %v", result, err)
	}
	c.f.Before = nil
	c.check("retried", factsWith(undelivered, failing), 1, undelivered, failing)
	c.lastPing("retried", undelivered, failing)
	c.check("still", factsWith(undelivered, failing), 1, undelivered, failing)
}

func TestLongErrorsLeaveRoomForEveryCause(t *testing.T) {
	c := newCauseCheck(t)
	undelivered, failing := causeCases[5], causeCases[7]
	c.check("long errors", with(factsWith(undelivered, failing), func(j *JobFacts) {
		j.LastDeliveryError += strings.Repeat(" forbidden", 1000)
		j.LastError += strings.Repeat(" crash", 1000)
	}), 1, undelivered, failing)
	c.lastPing("long errors", undelivered, failing)
}

// Discord dedupes by one nonce only. A repeat of an earlier ping that history
// does not show yet must not count as proof of the cause added since.
func TestSharedPingDeduped(t *testing.T) {
	c := newCauseCheck(t)
	undelivered, failing := causeCases[5], causeCases[7]
	tick := func(j JobFacts) {
		if result, err := Tick(c.e, map[string]JobFacts{"j": j}); err != nil || len(result.Errors) != 0 {
			t.Fatalf("%+v, %v", result, err)
		}
	}
	c.f.EatPostResponse = true
	if result, err := Tick(c.e, map[string]JobFacts{"j": factsWith(undelivered)}); err != nil || len(result.Errors) == 0 {
		t.Fatalf("expected a lost reply: %+v, %v", result, err)
	}
	c.f.EatPostResponse = false
	c.f.Before = func(w http.ResponseWriter, method, path string, _ []byte) bool {
		lagging := method == "GET" && strings.HasSuffix(path, "/channels/"+c.thread+"/messages")
		if lagging {
			writeJSON(w, http.StatusOK, []any{})
		}
		return lagging
	}
	tick(factsWith(undelivered, failing))
	c.f.Before = nil
	c.check("history caught up", factsWith(undelivered, failing), 2, undelivered, failing)
	c.lastPing("history caught up", failing)
}
