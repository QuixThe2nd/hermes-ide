package hometasks

import (
	"bytes"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"testing"
	"time"
)

// takenBack are changes to a waiting task with a healthy job, and what brings
// its record back to where it was.
var takenBack = map[string]struct {
	change, undo func(*testing.T, *Env, string)
}{
	"cause": {tickWith(func(j *JobFacts) { j.Paused = true }), tickWith(func(*JobFacts) {})},
	"question": {updateTo(UpdateInput{NeedsYou: ptr("Which branch?")}),
		updateTo(UpdateInput{NeedsYou: ptr("")})},
	"text":  {updateTo(UpdateInput{What: ptr("weekly build")}), updateTo(UpdateInput{What: ptr("nightly build")})},
	"title": {updateTo(UpdateInput{Title: ptr("Renamed")}), updateTo(UpdateInput{Title: ptr("Check the build")})},
	// Nothing takes an outcome back yet, but its record must not say so either.
	"outcome": {func(_ *testing.T, e *Env, id string) { _ = closeAs(e, id, StateDone) },
		func(t *testing.T, e *Env, id string) {
			editTask(t, e, id, func(task *Task) { task.PendingClose, task.CloseReason, task.CloseTries = "", "", 0 })
		}},
}

func ptr(s string) *string { return &s }

func tickWith(change func(*JobFacts)) func(*testing.T, *Env, string) {
	return func(_ *testing.T, e *Env, _ string) {
		_, _ = Tick(e, map[string]JobFacts{"j": with(healthyJob(), change)})
	}
}

func updateTo(upd UpdateInput) func(*testing.T, *Env, string) {
	return func(t *testing.T, e *Env, id string) {
		t.Helper()
		if _, err := Update(e, id, upd); err != nil {
			t.Fatal(err)
		}
	}
}

// onEdit calls edited for every display edit. The server applies the edit
// first if that is asked for, and loses its answer if edited returns true.
func onEdit(f *fakeDiscord, applied bool, edited func() (lost bool)) {
	inner := false
	f.Before = func(w http.ResponseWriter, method, path string, body []byte) bool {
		if inner || method != "PATCH" || strings.Contains(string(body), `"archived"`) {
			return false
		}
		if applied {
			inner = true
			f.handle(httptest.NewRecorder(), httptest.NewRequest(method, path, bytes.NewReader(body)))
			inner = false
		}
		lost := edited()
		if lost {
			writeJSON(w, http.StatusInternalServerError, map[string]string{"message": "down"})
		}
		return lost
	}
}

// An edit whose answer never came may or may not be on Discord. If the task
// then returns to what Discord confirmed last, that must be sent again.
func TestUnconfirmedEditIsUnknown(t *testing.T) {
	for name, step := range takenBack {
		for _, trouble := range []string{"answer lost", "killed before the answer", "not applied"} {
			t.Run(name+"/"+trouble, func(t *testing.T) {
				eachMode(t, func(t *testing.T, kind int) {
					f := newFakeDiscord(t, "g")
					f.addChannel("c", kind)
					e := testEnv(t, f, "c", kind)
					in := baseCreate()
					in.What, in.Wake = "draft", Wake{Kind: WakeExistingJob, JobID: "j"}
					id := createOK(t, e, in).Task.ID
					// A new text channel post carries a marker until its first edit.
					updateTo(UpdateInput{What: ptr("nightly build")})(t, e, id)

					edits := 0
					var record []byte
					onEdit(f, trouble != "not applied", func() bool {
						edits++
						var err error
						if record, err = os.ReadFile(StorePath(e.Home)); err != nil {
							t.Error(err)
						}
						return trouble != "killed before the answer"
					})
					step.change(t, e, id)
					f.Before = nil
					if edits == 0 {
						t.Fatal("the change sent no edit")
					}
					if trouble == "killed before the answer" {
						if err := os.WriteFile(StorePath(e.Home), record, 0o600); err != nil {
							t.Fatal(err)
						}
					}

					renames := countRenames(f)
					step.undo(t, e, id)
					e.Now = e.Now.Add(ClaimTTLSeconds * time.Second) // a killed sender keeps its claim
					tickOK(t, e, map[string]JobFacts{"j": with(healthyJob(), func(j *JobFacts) { j.NextRunAt = future(2) })})
					if bad := shows(f, e, loadTask(t, e.Home, id)); bad != nil {
						t.Errorf("display is wrong: %q", bad)
					}
					want := 0
					if name == "title" && trouble != "not applied" {
						want = 1
					}
					if *renames != want {
						t.Errorf("spent %d renames, want %d", *renames, want)
					}

					// Once confirmed and unchanged it costs nothing.
					f.Before = func(_ http.ResponseWriter, method, path string, _ []byte) bool {
						t.Errorf("confirmed display sent %s %s", method, path)
						return false
					}
					if err := e.syncDisplay(id); err != nil {
						t.Error(err)
					}
				})
			})
		}
	}
}
