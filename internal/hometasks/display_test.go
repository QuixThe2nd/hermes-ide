package hometasks

import (
	"net/http"
	"strings"
	"testing"
)

// shows reports whether Discord displays the task's current record.
func shows(f *fakeDiscord, e *Env, task Task) (problems []string) {
	thread := f.channel(task.ThreadID)
	if !strings.HasPrefix(thread.Name, task.Title+" · ") {
		problems = append(problems, "name "+thread.Name)
	}
	content := func(channelID, messageID string) string {
		for _, m := range f.messages(channelID) {
			if m.ID == messageID {
				return strings.TrimLeft(m.Content, markerRunes) // a new post starts with its delivery's marker
			}
		}
		return "(missing)"
	}
	if got := content(task.ThreadID, task.FirstMessageID); got != FirstPost(&task) {
		problems = append(problems, "opening post "+got)
	}
	if task.ChannelKind == ChannelKindText {
		if got := content(task.ChannelID, task.StarterMessageID); got != StarterMessage(&task) {
			problems = append(problems, "starter "+got)
		}
	} else if got, want := strings.Join(thread.AppliedTags, ","), strings.Join(e.tagIDsFor(&task), ","); got != want {
		problems = append(problems, "tag "+got+" want "+want)
	}
	return problems
}

func countRenames(f *fakeDiscord) *int {
	renames := 0
	f.Before = func(_ http.ResponseWriter, method, path string, body []byte) bool {
		if method == "PATCH" && strings.Contains(string(body), `"name"`) {
			renames++
		}
		return false
	}
	return &renames
}

func TestDisplayCatchesUpAfterArchive(t *testing.T) {
	for _, kind := range []int{ChannelKindForum, ChannelKindText} {
		f := newFakeDiscord(t, "g")
		f.addChannel("c", kind)
		e := testEnv(t, f, "c", kind)
		in := baseCreate()
		in.Wake = Wake{Kind: WakeExistingJob, JobID: "j"}
		task := createOK(t, e, in).Task
		healthy := map[string]JobFacts{"j": {Exists: true, Enabled: true}}
		renames := countRenames(f)

		// Every part changes while Discord refuses edits.
		f.setArchived(task.ThreadID, true)
		title, what := "Renamed", "New instructions"
		if _, err := Update(e, task.ID, UpdateInput{Title: &title, What: &what}); err != nil {
			t.Fatal(err)
		}
		tickOK(t, e, healthy)
		if bad := shows(f, e, loadTask(t, e.Home, task.ID)); bad != nil {
			t.Errorf("kind %d: display did not catch up: %q", kind, bad)
		}

		// State changes reach the display without spending a rename.
		*renames = 0
		for _, facts := range []JobFacts{{Exists: true, Enabled: true, Paused: true}, healthy["j"]} {
			f.setArchived(task.ThreadID, true)
			tickOK(t, e, map[string]JobFacts{"j": facts})
			tickOK(t, e, map[string]JobFacts{"j": facts})
			if bad := shows(f, e, loadTask(t, e.Home, task.ID)); bad != nil {
				t.Errorf("kind %d paused=%v: display is stale: %q", kind, facts.Paused, bad)
			}
		}
		if *renames != 0 {
			t.Errorf("kind %d: state changes spent %d renames", kind, *renames)
		}
	}
}

func TestFailedDisplayUpdateIsRetried(t *testing.T) {
	for _, kind := range []int{ChannelKindForum, ChannelKindText} {
		f := newFakeDiscord(t, "g")
		f.addChannel("c", kind)
		e := testEnv(t, f, "c", kind)
		task := createOK(t, e, baseCreate()).Task
		f.Before = func(w http.ResponseWriter, method, _ string, _ []byte) bool {
			if method == "PATCH" {
				writeJSON(w, http.StatusInternalServerError, map[string]string{"message": "down"})
			}
			return method == "PATCH"
		}
		title, what := "Renamed", "New instructions"
		if _, err := Update(e, task.ID, UpdateInput{Title: &title, What: &what}); err != nil {
			t.Fatal(err)
		}
		f.Before = nil
		tickOK(t, e, nil)
		if bad := shows(f, e, loadTask(t, e.Home, task.ID)); bad != nil {
			t.Errorf("kind %d: failed update was not retried: %q", kind, bad)
		}
	}
}

// Records saved before display tracking carry no proof of what is shown.
func TestDisplayRepairsOlderRecords(t *testing.T) {
	f := newFakeDiscord(t, "g")
	f.addChannel("c", ChannelKindForum)
	e := testEnv(t, f, "c", ChannelKindForum)
	stale := createOK(t, e, baseCreate()).Task
	current := createOK(t, e, baseCreate()).Task
	if err := WithStore(e.Home, func(s *Store) (bool, error) {
		for i := range s.Tasks {
			s.Tasks[i].Shown = nil
		}
		s.FindByID(stale.ID).Title = "Changed while archived"
		return true, nil
	}); err != nil {
		t.Fatal(err)
	}
	renames := countRenames(f)
	tickOK(t, e, nil)
	for _, id := range []string{stale.ID, current.ID} {
		if bad := shows(f, e, loadTask(t, e.Home, id)); bad != nil {
			t.Errorf("older record not repaired: %q", bad)
		}
	}
	if *renames != 1 {
		t.Errorf("spent %d renames, want one for the stale name only", *renames)
	}

	// Once shown, an idle task costs no edits.
	f.Before = func(_ http.ResponseWriter, method, path string, _ []byte) bool {
		if method != "GET" {
			t.Errorf("idle task sent %s %s", method, path)
		}
		return false
	}
	tickOK(t, e, nil)
}

// The bridge confirms a watcher while holding the cron store's lock, so the
// call must not wait for Discord.
func TestActivatedDoesNotCallDiscord(t *testing.T) {
	f := newFakeDiscord(t, "g")
	f.addChannel("c", ChannelKindForum)
	e := testEnv(t, f, "c", ChannelKindForum)
	in := baseCreate()
	in.Wake = Wake{Kind: WakeJob, Prompt: "check", Schedule: "every 1h"}
	task := createOK(t, e, in).Task
	if err := WatcherError(e, task.ID, "disk full"); err != nil {
		t.Fatal(err)
	}
	if bad := shows(f, e, loadTask(t, e.Home, task.ID)); bad != nil {
		t.Fatalf("setup fault not shown: %q", bad)
	}
	if _, err := LinkJob(e, task.ID, "j"); err != nil {
		t.Fatal(err)
	}
	f.Before = func(_ http.ResponseWriter, method, path string, _ []byte) bool {
		t.Errorf("activation called %s %s", method, path)
		return false
	}
	if err := Activated(e, task.ID, "j", ""); err != nil {
		t.Fatal(err)
	}
	f.Before = nil
	tickOK(t, e, map[string]JobFacts{"j": {Exists: true, Enabled: true}})
	if bad := shows(f, e, loadTask(t, e.Home, task.ID)); bad != nil {
		t.Errorf("recovery not shown: %q", bad)
	}
}
