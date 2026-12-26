package hometasks

import (
	"net/http"
	"strings"
	"testing"
)

// unreadable makes one thread's message history answer with status.
func unreadable(threadID string, status int) func(http.ResponseWriter, string, string, []byte) bool {
	return func(w http.ResponseWriter, method, path string, _ []byte) bool {
		if method != "GET" || !strings.HasPrefix(path, "/channels/"+threadID+"/messages") {
			return false
		}
		writeJSON(w, status, map[string]string{"message": "unreadable"})
		return true
	}
}

func dueCreate() CreateInput {
	in := baseCreate()
	in.Wake = Wake{Kind: WakeDue, DueAt: past(1)}
	return in
}

func (f *fakeDiscord) threadsIn(parentID string) (n int) {
	f.mu.Lock()
	defer f.mu.Unlock()
	for _, ch := range f.channels {
		if ch.ParentID == parentID {
			n++
		}
	}
	return n
}

func TestUnreadableThreadDoesNotBlockOthers(t *testing.T) {
	for _, status := range []int{http.StatusInternalServerError, http.StatusForbidden} {
		f := newFakeDiscord(t, "g")
		f.addChannel("c", ChannelKindForum)
		e := testEnv(t, f, "c", ChannelKindForum)
		bad := createOK(t, e, baseCreate()).Task
		repaired := createOK(t, e, dueCreate()).Task
		interrupted := createOK(t, e, dueCreate()).Task
		f.deleteChannel(repaired.ThreadID)
		f.deleteChannel(interrupted.ThreadID)
		if err := WithStore(e.Home, func(s *Store) (bool, error) {
			// An older version stopped here without saying whether it posted.
			it := s.FindByID(interrupted.ID)
			it.State, it.ThreadID, it.FirstMessageID = StateCreating, "", ""
			return true, nil
		}); err != nil {
			t.Fatal(err)
		}

		f.Before = unreadable(bad.ThreadID, status)
		fresh, err := Create(e, dueCreate())
		if err != nil {
			t.Errorf("status %d: new task blocked: %v", status, err)
		}
		result, err := Tick(e, nil)
		if err != nil {
			t.Fatal(err)
		}
		for name, id := range map[string]string{"new": fresh.Task.ID, "repaired": repaired.ID, "interrupted": interrupted.ID} {
			if got := loadTask(t, e.Home, id); got.ThreadID == "" || got.LastPostedFor == "" {
				t.Errorf("status %d: %s task got no thread or reminder: %+v errors %v", status, name, got, result.Errors)
			}
		}
	}
}

// The answer to a thread creation can be lost after the thread exists.
func TestUnreadablePossibleOrphanIsNotDuplicated(t *testing.T) {
	f := newFakeDiscord(t, "g")
	f.addChannel("c", ChannelKindForum)
	e := testEnv(t, f, "c", ChannelKindForum)
	other := createOK(t, e, dueCreate()).Task
	f.Before = func(w http.ResponseWriter, method, path string, body []byte) bool {
		if method != "POST" || path != "/channels/c/threads" {
			return false
		}
		f.Before = nil
		r, _ := http.NewRequest(method, f.baseURL()+path, strings.NewReader(string(body)))
		if resp, err := http.DefaultClient.Do(r); err == nil {
			_ = resp.Body.Close()
		}
		writeJSON(w, http.StatusBadGateway, map[string]string{"message": "lost"})
		return true
	}
	created, err := Create(e, dueCreate())
	if err == nil || f.threadsIn("c") != 2 {
		t.Fatalf("setup: err %v, %d threads", err, f.threadsIn("c"))
	}
	var orphan string
	f.mu.Lock()
	for id, ch := range f.channels {
		if ch.ParentID == "c" && id != other.ThreadID {
			orphan = id
		}
	}
	f.mu.Unlock()

	f.Before = unreadable(orphan, http.StatusForbidden)
	result, err := Tick(e, nil)
	if err != nil {
		t.Fatal(err)
	}
	if f.threadsIn("c") != 2 {
		t.Error("created a duplicate while the first thread was unreadable")
	}
	if all := strings.Join(result.Errors, "\n"); !strings.Contains(all, created.Task.ID) || !strings.Contains(all, orphan) {
		t.Errorf("ambiguity not reported with its task and thread: %q", all)
	}
	if got := loadTask(t, e.Home, other.ID); got.LastPostedFor == "" {
		t.Error("another task's reminder was held back")
	}
	if _, err := Drop(e, created.Task.ID, ""); err == nil {
		t.Error("dropped without knowing whether a thread is left behind")
	}

	// Readable again: the thread is adopted, and the pending drop closes it.
	f.Before = nil
	tickOK(t, e, nil)
	if got := loadTask(t, e.Home, created.Task.ID); got.ThreadID != orphan || got.State != StateDropped || !f.channel(orphan).Archived {
		t.Errorf("orphan not resolved: %+v", got)
	}
	if f.threadsIn("c") != 2 {
		t.Errorf("%d threads", f.threadsIn("c"))
	}
}

// A thread deleted between the listing and the read cannot be an orphan, and
// a rejected creation cannot have left one.
func TestSettledCreationsAreNotAmbiguous(t *testing.T) {
	f := newFakeDiscord(t, "g")
	f.addChannel("c", ChannelKindForum)
	f.addChannel("stranger", 11)
	f.channels["stranger"].ParentID = "c"
	e := testEnv(t, f, "c", ChannelKindForum)
	f.Before = func(w http.ResponseWriter, method, _ string, _ []byte) bool {
		if method == "POST" {
			writeJSON(w, http.StatusBadRequest, map[string]string{"message": "rejected"})
		}
		return method == "POST"
	}
	rejected, err := Create(e, dueCreate())
	if err == nil {
		t.Fatal("rejection reported as success")
	}
	f.Before = unreadable("stranger", http.StatusForbidden)
	tickOK(t, e, nil)
	if got := loadTask(t, e.Home, rejected.Task.ID); got.ThreadID == "" {
		t.Error("a rejected creation was treated as a possible orphan")
	}

	old := createOK(t, e, dueCreate()).Task
	f.deleteChannel(old.ThreadID)
	if err := WithStore(e.Home, func(s *Store) (bool, error) {
		s.FindByID(old.ID).ThreadID = ""
		return true, nil
	}); err != nil {
		t.Fatal(err)
	}
	f.Before = unreadable("stranger", http.StatusNotFound)
	tickOK(t, e, nil)
	if got := loadTask(t, e.Home, old.ID); got.ThreadID == "" {
		t.Error("a deleted thread was treated as a possible orphan")
	}
}
