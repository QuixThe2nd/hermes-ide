package hometasks

import (
	"context"
	"net/http"
	"os"
	"strings"
	"testing"
	"time"
)

// troubledTask is a watcher task that shows Broken, or Needs you when asked.
func troubledTask(t *testing.T, kind int, needs string) (*fakeDiscord, *Env, Task) {
	t.Helper()
	f := newFakeDiscord(t, "g")
	f.addChannel("c", kind)
	e := testEnv(t, f, "c", kind)
	in := baseCreate()
	in.Wake = Wake{Kind: WakeExistingJob, JobID: "j"}
	task := createOK(t, e, in).Task
	if needs == "" {
		tickOK(t, e, map[string]JobFacts{"j": with(healthyJob(), func(j *JobFacts) { j.Paused = true })})
	} else if _, err := Update(e, task.ID, UpdateInput{NeedsYou: &needs}); err != nil {
		t.Fatal(err)
	}
	return f, e, loadTask(t, e.Home, task.ID)
}

// closedWrong lists what still differs from a closed task's display.
func closedWrong(t *testing.T, f *fakeDiscord, e *Env, id string) (problems []string) {
	t.Helper()
	task := loadTask(t, e.Home, id)
	if task.Open() || task.PendingClose != "" || !f.channel(task.ThreadID).Archived {
		problems = append(problems, "not closed: "+task.State)
	}
	texts := map[string]string{task.FirstMessageID: "opening post"}
	found := f.messages(task.ThreadID)
	if task.ChannelKind == ChannelKindText {
		texts[task.StarterMessageID] = "starter"
		found = append(found, f.messages(task.ChannelID)...)
	} else if tags := f.channel(task.ThreadID).AppliedTags; len(tags) != 0 {
		problems = append(problems, "tags "+strings.Join(tags, ","))
	}
	outcomes := 0
	for _, m := range found {
		if where := texts[m.ID]; where != "" {
			if strings.Contains(m.Content, "Broken") || !strings.Contains(m.Content, "— "+task.State) {
				problems = append(problems, where+": "+m.Content)
			}
			delete(texts, m.ID)
		} else if strings.Contains(m.Content, "— "+task.State) {
			outcomes++
		}
	}
	if outcomes != 1 {
		problems = append(problems, "outcome not posted exactly once")
	}
	for _, where := range texts {
		problems = append(problems, where+" missing")
	}
	return problems
}

func closeAs(e *Env, id, state string) error {
	if state == StateDone {
		_, err := Finish(e, id, "green")
		return err
	}
	_, err := Drop(e, id, "not needed")
	return err
}

func eachMode(t *testing.T, check func(t *testing.T, kind int)) {
	for name, kind := range map[string]int{"forum": ChannelKindForum, "text": ChannelKindText} {
		t.Run(name, func(t *testing.T) { check(t, kind) })
	}
}

func TestClosedTaskShowsItsOutcome(t *testing.T) {
	eachMode(t, func(t *testing.T, kind int) {
		for _, needs := range []string{"", "Which branch?"} {
			for _, state := range []string{StateDone, StateDropped} {
				f, e, task := troubledTask(t, kind, needs)
				renames := countRenames(f)
				if err := closeAs(e, task.ID, state); err != nil {
					t.Fatal(err)
				}
				if bad := closedWrong(t, f, e, task.ID); bad != nil || *renames != 0 {
					t.Errorf("%s from %s: %d renames, %q", state, task.State, *renames, bad)
				}
			}
		}
	})
}

// The result is posted once, and a display Discord keeps refusing delays the
// close by a few ticks at most.
func TestCloseWithoutADisplay(t *testing.T) {
	eachMode(t, func(t *testing.T, kind int) {
		for name, refused := range map[string]int{"once": 1, "always": 1000} {
			f, e, task := troubledTask(t, kind, "")
			f.Before = func(w http.ResponseWriter, method, _ string, body []byte) bool {
				if method != "PATCH" || strings.Contains(string(body), `"archived"`) || refused == 0 {
					return false
				}
				refused--
				writeJSON(w, http.StatusInternalServerError, map[string]string{"message": "down"})
				return true
			}
			err := closeAs(e, task.ID, StateDone)
			if err == nil || !strings.Contains(err.Error(), "outcome is posted") {
				t.Errorf("refused %s: close said %v", name, err)
			}
			if name == "once" {
				f.setArchived(task.ThreadID, true) // the user closes it meanwhile
			} else if res, err := Tick(e, nil); err != nil || len(res.Errors) != 1 {
				t.Errorf("refused again: tick said %v, %v", res, err)
			}
			tickOK(t, e, nil)
			after := loadTask(t, e.Home, task.ID)
			if after.State != StateDone || after.Result != "green" || !f.channel(task.ThreadID).Archived || len(f.messages(task.ThreadID)) != 3 {
				t.Errorf("refused %s: state %s, %d messages", name, after.State, len(f.messages(task.ThreadID)))
			}
			if bad := closedWrong(t, f, e, task.ID); name == "once" && bad != nil {
				t.Errorf("refused once: %q", bad)
			}
		}
	})
}

// A tick is sending the open state while the task closes.
func TestCloseDuringDisplayUpdate(t *testing.T) {
	eachMode(t, func(t *testing.T, kind int) {
		f, e, task := troubledTask(t, kind, "")
		other := *e
		other.client = nil
		closing := false
		f.Before = func(_ http.ResponseWriter, method, _ string, body []byte) bool {
			if method == "PATCH" && !closing && !strings.Contains(string(body), "archived") {
				closing = true
				_ = closeAs(&other, task.ID, StateDone)
				for range closeDisplayTries {
					_, _ = Tick(&other, nil) // however often it is checked, the sender is still at it
				}
			}
			return false
		}
		tickOK(t, e, map[string]JobFacts{"j": healthyJob()})
		if !closing {
			t.Fatal("the tick sent no display update")
		}
		for range 3 {
			tickOK(t, e, nil)
		}
		if bad := closedWrong(t, f, e, task.ID); bad != nil {
			t.Errorf("%q", bad)
		}
	})
}

// A tick died while sending the open state, so the close first waits for its
// claim to expire. That sends nothing and must not use up a try.
func TestWaitingForTheDisplayIsNoTry(t *testing.T) {
	reopens := func(body string) bool { return strings.Contains(body, `"archived":false`) }
	edits := func(body string) bool { return !strings.Contains(body, `"archived"`) }
	for name, refused := range map[string]func(body string) bool{"reopening": reopens, "edit": edits} {
		t.Run(name, func(t *testing.T) {
			eachMode(t, func(t *testing.T, kind int) {
				f, e, task := troubledTask(t, kind, "")
				var record []byte
				onEdit(f, false, func() bool {
					var err error
					if record, err = os.ReadFile(StorePath(e.Home)); err != nil {
						t.Error(err)
					}
					return true
				})
				_, _ = Tick(e, map[string]JobFacts{"j": healthyJob()})
				if err := os.WriteFile(StorePath(e.Home), record, 0o600); err != nil {
					t.Fatal(err)
				}

				f.Before = func(_ http.ResponseWriter, method, _ string, body []byte) bool {
					if method == "PATCH" {
						t.Errorf("sent %s while another process may be editing", body)
					}
					return false
				}
				e.Now = e.Now.Add(3 * time.Minute)
				if res, err := Finish(e, task.ID, "green"); res == nil || res.Task.PendingClose != StateDone || err != errCloseBusy {
					t.Fatalf("finish said %v, %v", res, err)
				}
				tickOK(t, e, nil)

				e.Now = e.Now.Add(ClaimTTLSeconds * time.Second)
				f.Before = func(w http.ResponseWriter, method, _ string, body []byte) bool {
					if method != "PATCH" || !refused(string(body)) {
						return false
					}
					writeJSON(w, http.StatusInternalServerError, map[string]string{"message": "down"})
					return true
				}
				for try := 1; try < closeDisplayTries; try++ {
					if res, err := Tick(e, nil); err != nil || len(res.Errors) != 1 {
						t.Errorf("failed try %d: tick said %v, %v", try, res, err)
					}
				}
				f.Before = nil
				tickOK(t, e, nil)
				if bad := closedWrong(t, f, e, task.ID); bad != nil {
					t.Errorf("%q", bad)
				}
			})
		})
	}
}

// A tick that runs out of time just before the display sends nothing either.
func TestRunningOutOfTimeIsNoTry(t *testing.T) {
	eachMode(t, func(t *testing.T, kind int) {
		f, e, task := troubledTask(t, kind, "")
		f.Before = func(w http.ResponseWriter, method, _ string, _ []byte) bool {
			if method == "PATCH" {
				writeJSON(w, http.StatusInternalServerError, map[string]string{"message": "down"})
			}
			return method == "PATCH"
		}
		_ = closeAs(e, task.ID, StateDone)
		for range closeDisplayTries - 2 {
			_, _ = Tick(e, nil)
		}
		f.Before = nil // one try is left

		client := e.discord()
		now := time.Now().Add(time.Hour) // no request runs into the real deadline
		client.clock = func() time.Time { return now }
		client.HTTP.Timeout = 0
		client.HTTP.Transport = intercept(func(r *http.Request) (*http.Response, error) {
			if deadline, _ := r.Context().Deadline(); !now.Before(deadline) {
				return nil, context.DeadlineExceeded
			}
			if r.Method == "GET" && strings.HasSuffix(r.URL.Path, "/messages") {
				now = now.Add(taskLimit) // the outcome is found, and that was all the time
			}
			return http.DefaultTransport.RoundTrip(r)
		})
		for range closeDisplayTries {
			if res, err := Tick(e, nil); err != nil || len(res.Errors) != 1 {
				t.Errorf("out of time: tick said %v, %v", res, err)
			}
		}
		client.HTTP.Transport = nil
		tickOK(t, e, nil)
		if bad := closedWrong(t, f, e, task.ID); bad != nil {
			t.Errorf("%q", bad)
		}
	})
}

// Finishing a task whose thread is gone builds a new one for the result.
func TestResultThreadShowsTheOutcome(t *testing.T) {
	eachMode(t, func(t *testing.T, kind int) {
		f, e, task := troubledTask(t, kind, "")
		f.deleteChannel(task.ThreadID)
		if err := closeAs(e, task.ID, StateDone); err != nil {
			t.Fatal(err)
		}
		bad := closedWrong(t, f, e, task.ID)
		if name := f.channel(loadTask(t, e.Home, task.ID).ThreadID).Name; bad != nil || !strings.HasSuffix(name, " · done") {
			t.Errorf("thread %q: %q", name, bad)
		}
	})
}

func TestClosedThreadOpensWithTheOutcome(t *testing.T) {
	_, e, task := troubledTask(t, ChannelKindForum, "")
	if err := closeAs(e, task.ID, StateDone); err != nil {
		t.Fatal(err)
	}
	owed, err := Unregistered(e)
	if err != nil || len(owed) != 1 || strings.Contains(owed[0].OpeningText, "Broken") {
		t.Errorf("opening for a closed task: %v, %v", owed, err)
	}
}
