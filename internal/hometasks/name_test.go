package hometasks

import (
	"encoding/json"
	"net/http"
	"strings"
	"testing"
)

// recordRenames lists the names sent to Discord. While refuse is an HTTP
// status, that is the answer to them.
func recordRenames(f *fakeDiscord, refuse *int) *[]string {
	var sent []string
	f.Before = func(w http.ResponseWriter, method, _ string, body []byte) bool {
		var edit struct{ Name *string }
		if method != "PATCH" || json.Unmarshal(body, &edit) != nil || edit.Name == nil {
			return false
		}
		sent = append(sent, *edit.Name)
		if *refuse != 0 {
			writeJSON(w, *refuse, map[string]any{"message": "refused", "retry_after": 600})
		}
		return *refuse != 0
	}
	return &sent
}

// namedByOlder leaves a task as a build that put the state in thread names
// did: under that name, with the bare title recorded as shown.
func namedByOlder(t *testing.T, f *fakeDiscord, e *Env, id, name string) {
	t.Helper()
	editTask(t, e, id, func(task *Task) { task.Shown["title"] = task.Title })
	setName(f, loadTask(t, e.Home, id).ThreadID, name)
}

func setName(f *fakeDiscord, threadID, name string) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.channels[threadID].Name = name
}

func TestThreadIsNamedByItsTitleAlone(t *testing.T) {
	eachMode(t, func(t *testing.T, kind int) {
		for _, typ := range []string{TypeReminder, TypeWaiting, TypeWorking} {
			f := newFakeDiscord(t, "g")
			f.addChannel("c", kind)
			e := testEnv(t, f, "c", kind)
			in := baseCreate()
			in.Type, in.Wake = typ, Wake{Kind: WakeExistingJob, JobID: "j"}
			if typ == TypeWorking {
				in.Wake = Wake{Kind: WakeCheckBy, CheckBy: future(2)}
			}
			id := createOK(t, e, in).Task.ID
			accept := 0
			renames := recordRenames(f, &accept)
			named := func(when, title string, spent int) {
				t.Helper()
				if name := f.channel(loadTask(t, e.Home, id).ThreadID).Name; name != title || len(*renames) != spent {
					t.Errorf("%s, %s: thread is named %q after renames %q, want %q after %d", typ, when, name, *renames, title, spent)
				}
				if owed := unregistered(t, e); len(owed) != 1 || owed[0].ThreadName != title {
					t.Errorf("%s, %s: registered as %+v, want the name %q", typ, when, owed, title)
				}
			}
			named("created", in.Title, 0)
			tickOK(t, e, map[string]JobFacts{"j": with(healthyJob(), func(j *JobFacts) { j.Paused = true })})
			named("job paused", in.Title, 0)
			updateTo(UpdateInput{NeedsYou: ptr("Which branch?")})(t, e, id)
			named("needs you", in.Title, 0)
			updateTo(UpdateInput{NeedsYou: ptr("")})(t, e, id)
			tickOK(t, e, map[string]JobFacts{"j": healthyJob()})
			named("recovered", in.Title, 0)
			updateTo(UpdateInput{Title: ptr("Renamed")})(t, e, id)
			named("title edited", "Renamed", 1)
			f.deleteChannel(loadTask(t, e.Home, id).ThreadID)
			tickOK(t, e, map[string]JobFacts{"j": healthyJob()})
			named("rebuilt", "Renamed", 1)
			if err := closeAs(e, id, StateDone); err != nil {
				t.Fatal(err)
			}
			named("finished", "Renamed", 1)
		}
	})
}

// Names set by a build that put the state in them are corrected once. Until
// Discord allows that, everything else goes on.
func TestOldNameIsCorrectedOnce(t *testing.T) {
	long := strings.Repeat("x", 90)
	for old, title := range map[string]string{
		"Check the build · reminder set": "Check the build",
		"Check the build · waiting":      "Check the build",
		"Check the build · working":      "Check the build",
		"Check the build · needs you":    "Check the build",
		"Check the build · broken":       "Check the build",
		"Check the build · done":         "Check the build",
		"Check the build · dropped":      "Check the build",
		"Builds · waiting · working":     "Builds · waiting",
		long[:89] + "… · waiting":        long + "xx",
	} {
		t.Run(old, func(t *testing.T) {
			eachMode(t, func(t *testing.T, kind int) {
				f := newFakeDiscord(t, "g")
				f.addChannel("c", kind)
				e := testEnv(t, f, "c", kind)
				watched, due := baseCreate(), dueCreate()
				watched.Title, watched.Wake = title, Wake{Kind: WakeExistingJob, JobID: "j"}
				id, other := createOK(t, e, watched).Task.ID, createOK(t, e, due).Task.ID
				namedByOlder(t, f, e, id, old)

				refuse := http.StatusTooManyRequests
				renames := recordRenames(f, &refuse)
				paused := map[string]JobFacts{"j": with(healthyJob(), func(j *JobFacts) { j.Paused = true })}
				tickOK(t, e, paused)
				tickOK(t, e, paused)
				task := loadTask(t, e.Home, id)
				if bad := shows(f, e, task); len(*renames) != 2 || task.State != StateBroken || len(bad) != 1 || bad[0] != "name "+old {
					t.Errorf("refused: state %s, renames %q, wrong: %q", task.State, *renames, bad)
				}
				if got := len(f.messages(task.ThreadID)); got != 2 {
					t.Errorf("refused: %d messages, want the opening post and the ping", got)
				}
				if loadTask(t, e.Home, other).LastPostedFor == "" {
					t.Error("the refused rename held back another task's reminder")
				}

				refuse, *renames = 0, nil
				tickOK(t, e, paused)
				tickOK(t, e, map[string]JobFacts{"j": healthyJob()})
				updateTo(UpdateInput{NeedsYou: ptr("Which branch?")})(t, e, id)
				tickOK(t, e, map[string]JobFacts{"j": healthyJob()})
				if bad := shows(f, e, loadTask(t, e.Home, id)); bad != nil || len(*renames) != 1 {
					t.Errorf("allowed: renames %q, wrong: %q", *renames, bad)
				}
			})
		})
	}
}

// The name can be on Discord although its answer was lost.
func TestLostAnswerToTheCorrectionCostsNoSecondRename(t *testing.T) {
	f, e, task := troubledTask(t, ChannelKindForum, "")
	namedByOlder(t, f, e, task.ID, task.Title+" · waiting")
	paused := map[string]JobFacts{"j": with(healthyJob(), func(j *JobFacts) { j.Paused = true })}
	sent := 0
	onEdit(f, true, func() bool { sent++; return true })
	_, _ = Tick(e, paused)
	f.Before = nil
	renames := countRenames(f)
	tickOK(t, e, paused)
	if name := f.channel(task.ThreadID).Name; sent != 1 || *renames != 0 || name != task.Title {
		t.Errorf("name %q after %d edits and %d more renames", name, sent, *renames)
	}
}

func TestAdoptedOldNameIsCorrected(t *testing.T) {
	eachMode(t, func(t *testing.T, kind int) {
		f, e, id, threadID := lostThread(t, kind)
		title := loadTask(t, e.Home, id).Title
		setName(f, threadID, title+" · reminder set")
		renames := countRenames(f)
		tickOK(t, e, nil)
		tickOK(t, e, nil)
		task := loadTask(t, e.Home, id)
		if name := f.channel(threadID).Name; task.ThreadID != threadID || name != title || *renames != 1 {
			t.Errorf("thread %s, now task's thread %s: named %q after %d renames", threadID, task.ThreadID, name, *renames)
		}
	})
}

func TestOldNameDoesNotDelayTheClose(t *testing.T) {
	eachMode(t, func(t *testing.T, kind int) {
		for _, state := range []string{StateDone, StateDropped} {
			f, e, task := troubledTask(t, kind, "")
			namedByOlder(t, f, e, task.ID, task.Title+" · waiting")
			refuse := http.StatusTooManyRequests
			recordRenames(f, &refuse)
			tickOK(t, e, map[string]JobFacts{"j": healthyJob()})
			if err := closeAs(e, task.ID, state); err != nil {
				t.Fatal(err)
			}
			if bad := closedWrong(t, f, e, task.ID); bad != nil {
				t.Errorf("%s: %q", state, bad)
			}
		}
	})
}

func TestOldClosedTaskIsLeftAlone(t *testing.T) {
	eachMode(t, func(t *testing.T, kind int) {
		for _, state := range []string{StateDone, StateDropped} {
			f, e, task := troubledTask(t, kind, "")
			if err := closeAs(e, task.ID, state); err != nil {
				t.Fatal(err)
			}
			old := task.Title + " · working"
			namedByOlder(t, f, e, task.ID, old)
			f.Before = func(_ http.ResponseWriter, method, path string, body []byte) bool {
				if method != "GET" {
					t.Errorf("%s: sent %s %s %s", state, method, path, body)
				}
				return false
			}
			tickOK(t, e, nil)
			tickOK(t, e, nil)
			if thread := f.channel(task.ThreadID); !thread.Archived || thread.Name != old {
				t.Errorf("%s: archived %v, named %q", state, thread.Archived, thread.Name)
			}
		}
	})
}

// Only a name with a state in it came from the older build. The user chose any
// other, also when Discord could not say at first which one it is.
func TestNameSetByHandIsKept(t *testing.T) {
	eachMode(t, func(t *testing.T, kind int) {
		f, e, task := troubledTask(t, kind, "Which branch?")
		namedByOlder(t, f, e, task.ID, "My own name")
		f.Before = func(w http.ResponseWriter, method, path string, _ []byte) bool {
			down := method == "GET" && path == "/channels/"+task.ThreadID
			if down {
				writeJSON(w, http.StatusInternalServerError, map[string]string{"message": "down"})
			}
			return down
		}
		_, _ = Tick(e, nil)
		renames := countRenames(f)
		tickOK(t, e, nil)
		tickOK(t, e, nil)
		if name := f.channel(task.ThreadID).Name; name != "My own name" || *renames != 0 {
			t.Errorf("named %q after %d renames", name, *renames)
		}
	})
}
