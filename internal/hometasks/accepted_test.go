package hometasks

import (
	"net/http"
	"os"
	"strings"
	"testing"
	"time"
)

func closeWith(e *Env, id, state, text string) (*CloseResult, error) {
	if state == StateDone {
		return Finish(e, id, text)
	}
	return Drop(e, id, text)
}

func editTask(t *testing.T, e *Env, id string, change func(*Task)) {
	t.Helper()
	if err := WithStore(e.Home, func(s *Store) (bool, error) {
		change(s.FindByID(id))
		return true, nil
	}); err != nil {
		t.Fatal(err)
	}
}

// Once an outcome is saved it completes by itself, so whatever keeps it from
// completing now must not read as a refusal, and repeating it must be harmless.
func TestSavedOutcomeIsAccepted(t *testing.T) {
	const text = "green"
	refuse := func(f *fakeDiscord, matches func(method, path, body string) bool) (restore func()) {
		f.Before = func(w http.ResponseWriter, method, path string, body []byte) bool {
			if !matches(method, path, string(body)) {
				return false
			}
			writeJSON(w, http.StatusInternalServerError, map[string]string{"message": "down"})
			return true
		}
		return func() { f.Before = nil }
	}
	for name, c := range map[string]struct {
		hinder  func(t *testing.T, f *fakeDiscord, e *Env, task Task, state string) (restore func())
		only    string        // the outcome this can happen to; "" is both
		expires time.Duration // a claim nobody could release
	}{
		"owner unknown": {only: StateDone, hinder: func(t *testing.T, _ *fakeDiscord, e *Env, task Task, _ string) func() {
			owner := e.OwnerID
			e.OwnerID = ""
			editTask(t, e, task.ID, func(t *Task) { t.OwnerID = "" })
			return func() { e.OwnerID = owner }
		}},
		"post refused": {hinder: func(_ *testing.T, f *fakeDiscord, _ *Env, _ Task, _ string) func() {
			return refuse(f, func(method, path, _ string) bool { return method == "POST" })
		}},
		"reply lost": {hinder: func(_ *testing.T, f *fakeDiscord, _ *Env, _ Task, _ string) func() {
			f.EatPostResponse = true
			return func() { f.EatPostResponse = false }
		}},
		"history unreadable": {hinder: func(_ *testing.T, f *fakeDiscord, _ *Env, _ Task, _ string) func() {
			return refuse(f, func(method, path, _ string) bool { return method == "GET" && strings.Contains(path, "/messages") })
		}},
		"display refused": {hinder: func(_ *testing.T, f *fakeDiscord, _ *Env, _ Task, _ string) func() {
			return refuse(f, func(method, _, body string) bool { return method == "PATCH" && !strings.Contains(body, `"archived"`) })
		}},
		"display being updated": {hinder: func(t *testing.T, _ *fakeDiscord, e *Env, task Task, _ string) func() {
			editTask(t, e, task.ID, func(t *Task) { t.AcquireClaim(displayClaim, e.now()) })
			return func() { e.releaseClaim(task.ID, displayClaim) }
		}},
		"archive refused": {hinder: func(_ *testing.T, f *fakeDiscord, _ *Env, _ Task, _ string) func() {
			return refuse(f, func(method, _, body string) bool { return method == "PATCH" && strings.Contains(body, `"archived"`) })
		}},
		"thread and channel gone": {only: StateDone, hinder: func(_ *testing.T, f *fakeDiscord, e *Env, task Task, _ string) func() {
			f.deleteChannel(task.ThreadID)
			return refuse(f, func(_, path, _ string) bool { return strings.HasSuffix(path, "/channels/"+e.Channel.ID) })
		}},
		"record not writable at the end": {expires: time.Hour, hinder: func(t *testing.T, f *fakeDiscord, e *Env, _ Task, _ string) func() {
			var saved []byte
			f.Before = func(_ http.ResponseWriter, method, _ string, body []byte) bool {
				if method == "PATCH" && strings.Contains(string(body), `"archived":true`) && saved == nil {
					saved, _ = os.ReadFile(StorePath(e.Home))
					_ = os.WriteFile(StorePath(e.Home), []byte("{bad"), 0o600)
				}
				return false
			}
			return func() {
				if err := os.WriteFile(StorePath(e.Home), saved, 0o600); err != nil || saved == nil {
					t.Fatal("the record was never lost", err)
				}
			}
		}},
		"an earlier call died": {expires: time.Hour, hinder: func(t *testing.T, _ *fakeDiscord, e *Env, task Task, state string) func() {
			editTask(t, e, task.ID, func(t *Task) {
				t.PendingClose, t.CloseReason = state, text
				t.AcquireClaim("close", e.now())
			})
			return func() {}
		}},
	} {
		t.Run(name, func(t *testing.T) {
			eachMode(t, func(t *testing.T, kind int) {
				for _, state := range []string{StateDone, StateDropped} {
					if c.only != "" && c.only != state {
						continue
					}
					f, e, task := troubledTask(t, kind, "")
					restore := c.hinder(t, f, e, task, state)
					res, err := closeWith(e, task.ID, state, text)
					if err == nil || res == nil || res.AlreadyDone || res.Task.ID != task.ID || res.Task.PendingClose != state {
						t.Fatalf("%s: got %+v, %v", state, res, err)
					}
					restore()
					if c.expires == 0 {
						restore = c.hinder(t, f, e, task, state)
					}
					// A repeat may find the outcome posted, and complete it.
					res, err = closeWith(e, task.ID, state, text)
					if res == nil || res.AlreadyDone || (err == nil) != (res.Task.State == state) {
						t.Fatalf("%s again: got %+v, %v", state, res, err)
					}
					if c.expires == 0 {
						restore()
					}
					e.Now = e.now().Add(c.expires)
					tickOK(t, e, nil)
					if bad := closedWrong(t, f, e, task.ID); bad != nil {
						t.Errorf("%s: %q", state, bad)
					}
					if res, err = closeWith(e, task.ID, state, text); err != nil || !res.AlreadyDone {
						t.Errorf("%s when closed: got %+v, %v", state, res, err)
					}
				}
			})
		})
	}
}

// The next check may overtake a call that hangs beyond its claim.
func TestOutcomeCompletedElsewhere(t *testing.T) {
	eachMode(t, func(t *testing.T, kind int) {
		f, e, task := troubledTask(t, kind, "")
		other := *e
		other.client, other.Now = nil, e.now().Add(time.Hour)
		overtaken := false
		f.Before = func(_ http.ResponseWriter, method, _ string, body []byte) bool {
			if method == "PATCH" && strings.Contains(string(body), `"archived":true`) && !overtaken {
				overtaken = true
				_, _ = Tick(&other, nil)
			}
			return false
		}
		res, err := Finish(e, task.ID, "green")
		if err != nil || !res.AlreadyDone || res.Task.State != StateDone || res.Task.Result != "green" || !overtaken {
			t.Errorf("got %+v, %v", res, err)
		}
	})
}

func TestUnsavedOutcomeIsRefused(t *testing.T) {
	f, e, task := troubledTask(t, ChannelKindForum, "")
	editTask(t, e, task.ID, func(t *Task) { t.AcquireClaim("reminder:x", e.now()) })
	if res, err := Finish(e, task.ID, "green"); err == nil || res != nil || loadTask(t, e.Home, task.ID).PendingClose != "" {
		t.Errorf("during another action: got %+v, %v", res, err)
	}
	e.releaseClaim(task.ID, "reminder:x")
	f.FailPosts = 1
	if res, _ := Finish(e, task.ID, "green"); res == nil {
		t.Fatal("a saved outcome was refused")
	}
	if res, err := Finish(e, task.ID, "red"); err == nil || res != nil {
		t.Errorf("another result: got %+v, %v", res, err)
	}
	if res, err := Drop(e, task.ID, "green"); err == nil || res != nil {
		t.Errorf("another outcome: got %+v, %v", res, err)
	}
	tickOK(t, e, nil)
	if closed := loadTask(t, e.Home, task.ID); closed.State != StateDone || closed.Result != "green" {
		t.Errorf("closed as %s: %q", closed.State, closed.Result)
	}
}
