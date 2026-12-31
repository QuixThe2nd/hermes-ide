package hometasks

import (
	"cmp"
	"net/http"
	"strings"
	"testing"
	"time"
)

// asked is what the gateway is told that the task needs its owner for.
func asked(t *testing.T, e *Env, task Task) *Ask {
	t.Helper()
	found, err := ThreadTask(e, task.ThreadID, e.OwnerID, "")
	if err != nil || found == nil {
		t.Fatalf("the owner must find the task: %v, %v", found, err)
	}
	return found.Request
}

// says fails unless the request is there and contains every text.
func says(t *testing.T, step string, ask *Ask, texts ...string) {
	t.Helper()
	if ask == nil {
		t.Errorf("%s: no request, want one with %q", step, texts)
		return
	}
	for _, text := range texts {
		if !strings.Contains(ask.What, text) {
			t.Errorf("%s: %q lacks %q", step, ask.What, text)
		}
	}
}

func nothingAsked(t *testing.T, step string, ask *Ask) {
	t.Helper()
	if ask != nil {
		t.Errorf("%s: still asks %+v", step, *ask)
	}
}

// pausedJob is what makes the task "broken job" broken.
var pausedJob = map[string]JobFacts{"j": with(healthyJob(), func(j *JobFacts) { j.Paused = true })}

// condition is something other than a question that needs the owner.
type condition struct {
	kind string // of task
	wake Wake
	what string // names it in the request
	// over ends it without closing the task.
	over func(t *testing.T, e *Env, id string)
	// again is set if it comes back when a question of the agent is answered.
	again bool
}

func moved(upd UpdateInput) func(*testing.T, *Env, string) {
	return func(t *testing.T, e *Env, id string) { updateOK(t, e, id, upd) }
}

var conditions = map[string]condition{
	"reminder": {TypeReminder, Wake{Kind: WakeDue, DueAt: past(1)}, "nightly build",
		moved(UpdateInput{DueAt: ptr(future(1))}), true},
	"repeating reminder": {TypeReminder, Wake{Kind: WakeDue, DueAt: past(1), RepeatEverySeconds: 7200}, "nightly build",
		moved(UpdateInput{DueAt: ptr(future(1))}), true},
	"check-by": {TypeWaiting, Wake{Kind: WakeCheckBy, CheckBy: past(2)}, "check-by time",
		moved(UpdateInput{CheckBy: ptr(future(1))}), true},
	"stalled work": {TypeWorking, Wake{Kind: WakeCheckBy, CheckBy: past(2)}, "no update for an hour",
		moved(UpdateInput{Progress: ptr("Going on")}), false},
	"stalled work with a new time": {TypeWorking, Wake{Kind: WakeCheckBy, CheckBy: past(2)}, "no update for an hour",
		moved(UpdateInput{CheckBy: ptr(future(1))}), false},
	"broken job": {TypeWaiting, Wake{Kind: WakeExistingJob, JobID: "j"}, "is paused",
		func(t *testing.T, e *Env, _ string) { tickOK(t, e, map[string]JobFacts{"j": healthyJob()}) }, true},
}

// arrange creates a task whose condition holds but has not been pinged yet.
func (c condition) arrange(t *testing.T, kind int) (*fakeDiscord, *Env, Task) {
	t.Helper()
	f := newFakeDiscord(t, "g")
	f.addChannel("c", kind)
	e := testEnv(t, f, "c", kind)
	in := baseCreate()
	in.Type, in.Wake, in.SourceLink = c.kind, c.wake, "https://example.com/case/4471"
	task := createOK(t, e, in).Task
	silent(t, e, task.ID)
	return f, e, task
}

// silent makes work stall: nobody has reported on it for hours.
func silent(t *testing.T, e *Env, id string) {
	t.Helper()
	editTask(t, e, id, func(t *Task) { t.CreatedAt, t.ReportedAt = past(5), "" })
}

// The owner answers the ping they read, so whoever handles the answer must be
// told the same, whichever ping it was.
func TestRequestIsWhatThePingSaid(t *testing.T) {
	check := func(t *testing.T, f *fakeDiscord, e *Env, task Task, what string) {
		t.Helper()
		pings := ownerPings(f, e, task.ThreadID)
		if len(pings) != 1 {
			t.Fatalf("want one ping, got %q", pings)
		}
		said, guidance, _ := strings.Cut(pings[0], "\nWhere: ")
		where, reply, _ := strings.Cut(guidance, "\nReply here: ")
		ask := asked(t, e, task)
		if says(t, "pinged", ask, what); ask == nil {
			return
		}
		// Only the form of a time differs: Discord's own, or the record's.
		if shown := strings.ReplaceAll(ask.What, past(2), zoned(past(2))); !strings.HasSuffix(said, shown) {
			t.Errorf("the ping said %q, the request %q", said, shown)
		}
		if link := cmp.Or(ask.Link, ThreadURL("g", task.ThreadID)); where != link || reply != ask.Reply {
			t.Errorf("the ping said %q and %q, the request %q and %q", where, reply, link, ask.Reply)
		}
	}
	for name, c := range conditions {
		t.Run(name, func(t *testing.T) {
			eachMode(t, func(t *testing.T, kind int) {
				f, e, task := c.arrange(t, kind)
				nothingAsked(t, "not pinged yet", asked(t, e, task))
				tickOK(t, e, pausedJob)
				check(t, f, e, task, c.what)
			})
		})
	}
	t.Run("question", func(t *testing.T) {
		eachMode(t, func(t *testing.T, kind int) {
			f, e, task := startWork(t, kind)
			if _, err := request(t, e, task.ID, map[string]any{"needs_you": "Approve the release.",
				"needs_you_link": "https://example.com/release", "needs_you_reply": `"approved"`}); err != nil {
				t.Fatal(err)
			}
			check(t, f, e, task, "Approve the release.")
		})
	})
}

func TestRequestEndsWithItsCause(t *testing.T) {
	ends := map[string]func(t *testing.T, e *Env, id string){
		"finished": func(t *testing.T, e *Env, id string) {
			if err := closeAs(e, id, StateDone); err != nil {
				t.Fatal(err)
			}
		},
		"dropped": func(t *testing.T, e *Env, id string) {
			if err := closeAs(e, id, StateDropped); err != nil {
				t.Fatal(err)
			}
		},
		"closing": func(t *testing.T, e *Env, id string) {
			editTask(t, e, id, func(t *Task) { t.PendingClose = StateDone })
		},
	}
	for name, c := range conditions {
		for how, end := range ends {
			t.Run(name+" "+how, func(t *testing.T) {
				_, e, task := c.arrange(t, ChannelKindForum)
				tickOK(t, e, pausedJob)
				says(t, "pinged", asked(t, e, task), c.what)
				end(t, e, task.ID)
				nothingAsked(t, how, asked(t, e, task))
			})
		}
		t.Run(name+" over", func(t *testing.T) {
			_, e, task := c.arrange(t, ChannelKindForum)
			tickOK(t, e, pausedJob)
			says(t, "pinged", asked(t, e, task), c.what)
			c.over(t, e, task.ID)
			nothingAsked(t, "over", asked(t, e, task))
			tickOK(t, e, nil)
			nothingAsked(t, "checked again", asked(t, e, task))
		})
	}
}

// The agent waits for the answer to its question, so nothing may hide it. The
// rest is still there once it is answered, except that asking and clearing are
// updates, which show that the work goes on.
func TestQuestionComesFirst(t *testing.T) {
	for name, c := range conditions {
		for _, first := range []string{"question", "condition"} {
			t.Run(name+", first the "+first, func(t *testing.T) {
				_, e, task := c.arrange(t, ChannelKindForum)
				ask := func() {
					if _, err := reportNeed(t, e, task.ID, "Which branch?"); err != nil {
						t.Fatal(err)
					}
				}
				if first == "question" {
					ask()
					silent(t, e, task.ID)
				}
				tickOK(t, e, pausedJob)
				if first == "condition" {
					says(t, "pinged", asked(t, e, task), c.what)
					ask()
				}
				if got := asked(t, e, task); got == nil || got.What != "Which branch?" {
					t.Errorf("the question is hidden by %+v", got)
				}
				if _, err := reportNeed(t, e, task.ID, ""); err != nil {
					t.Fatal(err)
				}
				if c.again {
					says(t, "answered", asked(t, e, task), c.what)
				} else {
					nothingAsked(t, "answered", asked(t, e, task))
				}
			})
		}
	}
}

// A reminder that is still owed has asked for nothing, also when a new
// interval marks earlier times as covered.
func TestOwedReminderIsNoRequestYet(t *testing.T) {
	f, e, task := conditions["reminder"].arrange(t, ChannelKindForum)
	f.FailPosts = 1
	if result, err := Tick(e, nil); err != nil || len(result.Errors) == 0 {
		t.Fatalf("expected a refused reminder: %+v, %v", result, err)
	}
	nothingAsked(t, "refused", asked(t, e, task))
	every := int64(7200)
	updateOK(t, e, task.ID, UpdateInput{RepeatEverySeconds: &every})
	nothingAsked(t, "new interval", asked(t, e, task))
	tickOK(t, e, nil)
	says(t, "posted", asked(t, e, task), "nightly build")
}

// The owner answers a repeating reminder long before it is due again. The
// answer ends that request only: the task stays open and later slots still ping.
func TestAnsweredReminderAsksAgainAtTheNextSlot(t *testing.T) {
	eachMode(t, func(t *testing.T, kind int) {
		f, e, task := conditions["repeating reminder"].arrange(t, kind)
		answer := func() Task { return updateOK(t, e, task.ID, UpdateInput{NeedsYou: ptr("")}) }
		pinged := func(step string, want int) {
			t.Helper()
			if pings := ownerPings(f, e, task.ThreadID); len(pings) != want {
				t.Fatalf("%s: want %d pings, got %q", step, want, pings)
			}
		}
		answer()
		tickAt(t, e, 0)
		says(t, "an early clear answers nothing", asked(t, e, task), "nightly build")

		posted := loadTask(t, e.Home, task.ID).LastPostedFor
		if after := answer(); !after.Open() || after.LastPostedFor != posted {
			t.Fatalf("the answer changed the schedule: %+v", after)
		}
		nothingAsked(t, "answered", asked(t, e, task))
		tickAt(t, e, 0.5)
		pinged("same slot", 1)
		nothingAsked(t, "same slot", asked(t, e, task))

		tickAt(t, e, 1)
		pinged("next slot", 2)
		says(t, "next slot", asked(t, e, task), "nightly build")

		answer()
		e.Now = testNow.Add(150 * time.Minute)
		hourly := int64(3600)
		updateOK(t, e, task.ID, UpdateInput{RepeatEverySeconds: &hourly})
		nothingAsked(t, "a new interval asks for nothing yet", asked(t, e, task))
		tickAt(t, e, 3)
		pinged("new interval", 3)
		says(t, "new interval", asked(t, e, task), "nightly build")
	})
}

// An update can arrive while the ping about silent work is on its way.
func TestUpdateDuringTheStallPing(t *testing.T) {
	f, e, task := startWork(t, ChannelKindForum)
	reported := false
	f.Before = func(_ http.ResponseWriter, method, path string, _ []byte) bool {
		if method == http.MethodPost && strings.HasSuffix(path, "/channels/"+task.ThreadID+"/messages") && !reported {
			reported = true
			if _, err := Update(e, task.ID, UpdateInput{Progress: ptr("Going on")}); err != nil {
				t.Error(err)
			}
		}
		return false
	}
	tickAt(t, e, 3)
	if pings := ownerPings(f, e, task.ThreadID); !reported || len(pings) != 1 {
		t.Fatalf("want an update during the ping, got %v and %q", reported, pings)
	}
	nothingAsked(t, "updated meanwhile", asked(t, e, task))
	tickAt(t, e, 9)
	if pings := ownerPings(f, e, task.ThreadID); len(pings) != 1 {
		t.Errorf("the same time pinged again: %q", pings)
	}
}

// The request names what the owner was pinged about and still has to put right.
func TestRequestNamesThePingedCauses(t *testing.T) {
	c := newCauseCheck(t)
	paused, undelivered := causeCases[2], causeCases[5]
	names := func(step string, want ...causeCase) {
		t.Helper()
		ask := asked(t, c.e, Task{ThreadID: c.thread})
		if says(t, step, ask, "fix the cron job or drop the task"); ask != nil {
			c.names(step+": request", ask.What, want...)
		}
	}
	c.check("one cause", factsWith(paused), 1, paused)
	names("one cause", paused)

	c.e.Now = c.e.Now.Add(time.Minute)
	c.f.FailPosts = 1
	both := with(factsWith(paused, undelivered), func(j *JobFacts) { j.CheckedAt = c.e.Now.Format(time.RFC3339Nano) })
	if result, err := Tick(c.e, map[string]JobFacts{"j": both}); err != nil || len(result.Errors) == 0 {
		t.Fatalf("expected a refused ping: %+v, %v", result, err)
	}
	names("the other one not pinged", paused)

	c.check("both", factsWith(paused, undelivered), 2, paused, undelivered)
	names("both", paused, undelivered)
	c.check("resumed", factsWith(undelivered), 2, undelivered)
	names("resumed", undelivered)
}

// Older builds kept the text of the shown cause only, and the first ones not
// even which causes there were.
func TestRequestOfABrokenJobSavedByOlderBuild(t *testing.T) {
	for name, tc := range map[string]struct {
		dropped []string
		pinged  bool
	}{
		"no texts":            {[]string{"fault_causes"}, true},
		"shown cause only":    {[]string{"fault_causes", "faults"}, true},
		"its ping still owed": {[]string{"fault_causes", "faults", "fault_pinged"}, false},
	} {
		t.Run(name, func(t *testing.T) {
			_, e, task := conditions["broken job"].arrange(t, ChannelKindForum)
			tickOK(t, e, pausedJob)
			olderBuildWrites(t, e, func(task map[string]any) {
				for _, field := range tc.dropped {
					delete(task, field)
				}
			})
			if ask := asked(t, e, task); tc.pinged {
				says(t, name, ask, "its cron job is paused.", "fix the cron job or drop the task")
			} else {
				nothingAsked(t, name, ask)
			}
		})
	}
}
