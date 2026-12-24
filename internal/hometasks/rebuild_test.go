package hometasks

import (
	"net/http"
	"strings"
	"testing"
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
