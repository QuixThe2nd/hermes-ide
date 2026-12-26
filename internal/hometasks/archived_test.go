package hometasks

import (
	"fmt"
	"net/http"
	"strings"
	"testing"
	"time"
)

// lostThread creates a task whose thread exists although Discord's answer to
// its creation never arrived, and which was archived since.
func lostThread(t *testing.T, kind int) (f *fakeDiscord, e *Env, taskID, threadID string) {
	t.Helper()
	f = newFakeDiscord(t, "g")
	f.addChannel("c", kind)
	e = testEnv(t, f, "c", kind)
	f.Before = func(w http.ResponseWriter, method, path string, body []byte) bool {
		if method != "POST" || !strings.HasSuffix(path, "/threads") {
			return false
		}
		f.Before = nil
		if resp, err := http.Post(f.baseURL()+path, "application/json", strings.NewReader(string(body))); err == nil {
			_ = resp.Body.Close()
		}
		writeJSON(w, http.StatusBadGateway, map[string]string{"message": "lost"})
		return true
	}
	created, err := Create(e, dueCreate())
	if err == nil || f.threadsIn("c") != 1 {
		t.Fatalf("setup: err %v, %d threads", err, f.threadsIn("c"))
	}
	for id, ch := range f.channels {
		if ch.ParentID == "c" {
			threadID = id
		}
	}
	f.setArchived(threadID, true)
	return f, e, created.Task.ID, threadID
}

func TestArchivedLostThreadIsReused(t *testing.T) {
	eachMode(t, func(t *testing.T, kind int) {
		f, e, taskID, threadID := lostThread(t, kind)
		title := "Check the nightly build" // so that the thread owes an edit, which an archived one refuses
		if _, err := Update(e, taskID, UpdateInput{Title: &title}); err != nil {
			t.Fatal(err)
		}
		tickOK(t, e, nil)
		task := loadTask(t, e.Home, taskID)
		if n := f.threadsIn("c"); n != 1 || task.ThreadID != threadID {
			t.Fatalf("%d threads, task uses %s instead of %s", n, task.ThreadID, threadID)
		}
		if problems := shows(f, e, task); problems != nil || f.channel(threadID).Archived || task.State != StateOpen {
			t.Errorf("after one check: state %s, archived %v, %v", task.State, f.channel(threadID).Archived, problems)
		}

		for _, state := range []string{StateDone, StateDropped} {
			f, e, taskID, threadID := lostThread(t, kind)
			if err := closeAs(e, taskID, state); err != nil {
				t.Fatal(err)
			}
			task := loadTask(t, e.Home, taskID)
			if n := f.threadsIn("c"); n != 1 || task.ThreadID != threadID {
				t.Fatalf("%s: %d threads, task uses %q instead of %s", state, n, task.ThreadID, threadID)
			}
			if task.FirstMessageID != "" { // a text thread dropped before its first post has none
				if problems := closedWrong(t, f, e, taskID); problems != nil {
					t.Errorf("%s: %v", state, problems)
				}
			}
		}
	})
}

// Discord hands out archived threads in pages, the last archived first. What
// was archived before the task existed cannot be its thread.
func TestArchivedLostThreadBehindOthers(t *testing.T) {
	f, e, taskID, threadID := lostThread(t, ChannelKindForum)
	old := &fakeChannel{ID: "old", ParentID: "c", Type: 11, Archived: true, ArchivedAt: testNow.Add(-time.Hour)}
	f.channels["old"] = old
	for i := range 230 {
		id := fmt.Sprint("later", i)
		f.channels[id] = &fakeChannel{ID: id, ParentID: "c", Type: 11,
			Messages: []fakeMessage{{ID: "m", Content: "Lunch?", Author: "someone"}}}
		f.setArchived(id, true)
	}
	f.Before = unreadable("old", http.StatusForbidden)
	tickOK(t, e, nil)
	if task := loadTask(t, e.Home, taskID); task.ThreadID != threadID || f.threadsIn("c") != 232 {
		t.Errorf("task uses %s instead of %s, %d threads", task.ThreadID, threadID, f.threadsIn("c"))
	}

	// Without it, the same search ends and a thread is created.
	f, e, taskID, threadID = lostThread(t, ChannelKindForum)
	f.channels["old"] = old
	f.deleteChannel(threadID)
	f.Before = unreadable("old", http.StatusForbidden)
	tickOK(t, e, nil)
	if task := loadTask(t, e.Home, taskID); task.ThreadID == "" || task.ThreadID == threadID {
		t.Errorf("no new thread: %+v", task)
	}
}

func TestUnreadableArchiveIsNotDuplicated(t *testing.T) {
	f, e, taskID, threadID := lostThread(t, ChannelKindForum)
	listing := func(w http.ResponseWriter, method, path string, _ []byte) bool {
		refused := strings.HasSuffix(path, "/threads/archived/public")
		if refused {
			writeJSON(w, http.StatusForbidden, map[string]string{"message": "Missing Access"})
		}
		return refused
	}
	for name, before := range map[string]func(http.ResponseWriter, string, string, []byte) bool{
		"thread": unreadable(threadID, http.StatusForbidden), "listing": listing,
	} {
		f.Before = before
		result, err := Tick(e, nil)
		if err != nil {
			t.Fatal(err)
		}
		if f.threadsIn("c") != 1 || !strings.Contains(strings.Join(result.Errors, "\n"), taskID) {
			t.Errorf("unreadable %s: %d threads, errors %q", name, f.threadsIn("c"), result.Errors)
		}
	}
	f.Before = nil
	tickOK(t, e, nil)
	if task := loadTask(t, e.Home, taskID); task.ThreadID != threadID || f.threadsIn("c") != 1 {
		t.Errorf("not reused once readable: %+v", task)
	}
}
