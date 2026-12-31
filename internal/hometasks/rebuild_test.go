package hometasks

import (
	"net/http"
	"strings"
	"testing"
	"time"
)

// halfBuilt leaves a text-mode task with a saved starter and, when withThread,
// a saved thread that never got its opening post.
func halfBuilt(t *testing.T, f *fakeDiscord, e *Env, withThread bool) Task {
	t.Helper()
	posts := 0
	f.Before = func(w http.ResponseWriter, method, path string, _ []byte) bool {
		if method != "POST" {
			return false
		}
		posts++
		if (withThread && posts < 3) || (!withThread && posts < 2) {
			return false
		}
		writeJSON(w, http.StatusInternalServerError, map[string]string{"message": "down"})
		return true
	}
	in := baseCreate()
	in.Wake = Wake{Kind: WakeDue, DueAt: past(1)}
	created, err := Create(e, in)
	f.Before = nil
	task := loadTask(t, e.Home, created.Task.ID)
	if err == nil || task.StarterMessageID == "" || (task.ThreadID != "") != withThread || displayComplete(&task) {
		t.Fatalf("setup: err %v task %+v", err, task)
	}
	return task
}

func removeHalf(f *fakeDiscord, task Task) {
	if task.ThreadID != "" {
		f.deleteChannel(task.ThreadID)
		return
	}
	f.mu.Lock()
	f.channels[task.ChannelID].Messages = nil
	f.mu.Unlock()
}

func TestRebuildDeletedHalfBuiltDisplay(t *testing.T) {
	for _, withThread := range []bool{false, true} {
		for _, finish := range []bool{false, true} {
			f := newFakeDiscord(t, "g")
			f.addChannel("c", ChannelKindText)
			e := testEnv(t, f, "c", ChannelKindText)
			broken := halfBuilt(t, f, e, withThread)
			removeHalf(f, broken)

			want := "Reminder"
			if finish {
				want = "all done"
				if _, err := Finish(e, broken.ID, want); err != nil {
					t.Errorf("thread=%v: finish never completes: %v", withThread, err)
					continue
				}
			} else if result, err := Tick(e, nil); err != nil || len(result.Errors) > 0 {
				t.Errorf("thread=%v: tick never recovers: %v %+v", withThread, err, result)
				continue
			}
			task := loadTask(t, e.Home, broken.ID)
			if task.ThreadID == "" || task.ThreadID == broken.ThreadID {
				t.Fatalf("thread=%v finish=%v: no replacement thread: %+v", withThread, finish, task)
			}
			delivered := 0
			for _, m := range f.messages(task.ThreadID) {
				if strings.Contains(m.Content, want) && strings.Contains(m.Content, "<@owner-1>") {
					delivered++
				}
			}
			if delivered != 1 {
				t.Errorf("thread=%v finish=%v: delivered %d times: %+v", withThread, finish, delivered, f.messages(task.ThreadID))
			}
		}
	}
}

// Only proof that our part is gone may discard it: an outage or a missing
// parent channel must leave the saved references alone.
func TestKeepHalfBuiltDisplayWithoutProof(t *testing.T) {
	for _, withThread := range []bool{false, true} {
		for _, status := range []int{http.StatusInternalServerError, http.StatusForbidden, http.StatusNotFound} {
			f := newFakeDiscord(t, "g")
			f.addChannel("c", ChannelKindText)
			e := testEnv(t, f, "c", ChannelKindText)
			broken := halfBuilt(t, f, e, withThread)
			f.Before = func(w http.ResponseWriter, _, _ string, _ []byte) bool {
				writeJSON(w, status, map[string]string{"message": "no"})
				return true
			}
			if err := ensureDisplay(e, broken.ID, "create"); err == nil {
				t.Fatal("unusable Discord reported success")
			}
			after := loadTask(t, e.Home, broken.ID)
			if after.StarterMessageID != broken.StarterMessageID || after.ThreadID != broken.ThreadID {
				t.Errorf("thread=%v status %d discarded the display: %+v", withThread, status, after)
			}
			f.Before = nil
			tickOK(t, e, nil)
			if got := loadTask(t, e.Home, broken.ID); got.StarterMessageID != broken.StarterMessageID {
				t.Errorf("thread=%v status %d: saved starter was not reused", withThread, status)
			}
		}
	}
}

// halfRebuilt leaves a text-mode task whose deleted thread was created again,
// but got no opening post because its history could not be read.
func halfRebuilt(t *testing.T, f *fakeDiscord, e *Env, in CreateInput) Task {
	t.Helper()
	old := createOK(t, e, in).Task
	f.deleteChannel(old.ThreadID)
	f.Before = func(w http.ResponseWriter, method, path string, _ []byte) bool {
		refused := method == "GET" && strings.HasSuffix(path, "/messages") && path != "/channels/"+old.ChannelID+"/messages"
		if refused {
			writeJSON(w, http.StatusInternalServerError, map[string]string{"message": "down"})
		}
		return refused
	}
	result, err := Tick(e, nil)
	f.Before = nil
	task := loadTask(t, e.Home, old.ID)
	if err != nil || len(result.Errors) != 1 || task.State != StateOpen || task.ThreadID == "" ||
		task.ThreadID == old.ThreadID || task.FirstMessageID != "" || len(f.messages(task.ThreadID)) != 0 {
		t.Fatalf("setup: err %v result %+v task %+v", err, result, task)
	}
	return task
}

// openingThenPing checks that the thread holds its opening post and, below it,
// one ping with this text.
func openingThenPing(t *testing.T, f *fakeDiscord, e *Env, id, text string) {
	t.Helper()
	task := loadTask(t, e.Home, id)
	msgs := f.messages(task.ThreadID)
	if len(msgs) != 2 || msgs[0].ID != task.FirstMessageID ||
		!strings.Contains(msgs[1].Content, "<@owner-1>") || !strings.Contains(msgs[1].Content, text) {
		t.Fatalf("want the opening post %s and then one ping with %q, got %+v", task.FirstMessageID, text, msgs)
	}
}

// Another process may replace a thread between a tick's look at it and the
// moment one of the senders reads the record.
func TestPingsWaitForOpeningPost(t *testing.T) {
	jobs := map[string]JobFacts{"job": {Exists: false}}
	for name, c := range map[string]struct {
		kind string
		wake Wake
		text string
		send func(e *Env, task *Task, result *TickResult) error
	}{
		"reminder": {TypeReminder, Wake{Kind: WakeDue, DueAt: past(1)}, "Reminder", func(e *Env, task *Task, result *TickResult) error {
			e.checkReminder(task, result)
			return nil
		}},
		"check-by": {TypeWaiting, Wake{Kind: WakeCheckBy, CheckBy: past(1)}, "check-by time", func(e *Env, task *Task, result *TickResult) error {
			e.checkByDeadline(task, result)
			return nil
		}},
		"stalled work": {TypeWorking, Wake{Kind: WakeCheckBy, CheckBy: past(1)}, "may have stalled", func(e *Env, task *Task, result *TickResult) error {
			e.checkByDeadline(task, result)
			return nil
		}},
		"job fault": {TypeWaiting, Wake{Kind: WakeExistingJob, JobID: "job"}, "is broken", func(e *Env, task *Task, result *TickResult) error {
			e.checkJob(task, jobs, result)
			return nil
		}},
		"setup fault": {TypeWaiting, Wake{Kind: WakeJob, Prompt: "look", Schedule: "every 1h"}, "is broken", func(e *Env, task *Task, _ *TickResult) error {
			return WatcherError(e, task.ID, "refused")
		}},
	} {
		t.Run(name, func(t *testing.T) {
			f := newFakeDiscord(t, "g")
			f.addChannel("c", ChannelKindText)
			e := testEnv(t, f, "c", ChannelKindText)
			in := baseCreate()
			in.Type, in.Wake = c.kind, c.wake
			task := halfRebuilt(t, f, e, in)
			e.Now = testNow.Add(2 * time.Hour) // late work has been silent for long enough
			send := func() {
				t.Helper()
				result := &TickResult{}
				if err := c.send(e, &task, result); err != nil || len(result.Errors) != 0 {
					t.Fatalf("send: %v %+v", err, result)
				}
			}
			send()
			if msgs := f.messages(task.ThreadID); len(msgs) != 0 {
				t.Errorf("sent before the opening post: %+v", msgs)
			}
			tickOK(t, e, jobs)
			send()
			tickOK(t, e, jobs)
			openingThenPing(t, f, e, task.ID, c.text)
		})
	}
}
