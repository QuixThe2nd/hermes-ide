package hometasks

import (
	"strings"
	"testing"
)

func unregistered(t *testing.T, e *Env) []NewThread {
	t.Helper()
	owed, err := Unregistered(e)
	if err != nil {
		t.Fatal(err)
	}
	return owed
}

func register(t *testing.T, e *Env, taskID, threadID string) {
	t.Helper()
	if err := Registered(e, taskID, threadID); err != nil {
		t.Fatal(err)
	}
}

func TestThreadIsOwedUntilConfirmed(t *testing.T) {
	for _, kind := range []int{ChannelKindForum, ChannelKindText} {
		f := newFakeDiscord(t, "g1")
		f.addChannel("chan1", kind)
		e := testEnv(t, f, "chan1", kind)
		first := createOK(t, e, baseCreate()).Task

		owed := unregistered(t, e)
		if len(owed) != 1 || owed[0].TaskID != first.ID || owed[0].ThreadID != first.ThreadID {
			t.Fatalf("kind %d: a new thread must be owed: %+v", kind, owed)
		}
		if owed[0].Marker == "" || !strings.Contains(owed[0].OpeningText, owed[0].Marker) {
			t.Fatalf("kind %d: the opening must carry its marker: %+v", kind, owed[0])
		}
		tickOK(t, e, nil)
		if len(unregistered(t, e)) != 1 {
			t.Fatalf("kind %d: only a confirmation may settle a thread", kind)
		}
		register(t, e, first.ID, first.ThreadID)
		tickOK(t, e, nil)
		if owed := unregistered(t, e); len(owed) != 0 {
			t.Fatalf("kind %d: a confirmed thread must stay settled: %+v", kind, owed)
		}

		f.deleteChannel(first.ThreadID)
		tickOK(t, e, nil)
		replaced := loadTask(t, e.Home, first.ID)
		register(t, e, first.ID, first.ThreadID) // a late answer about the old thread
		if owed := unregistered(t, e); len(owed) != 1 || owed[0].ThreadID != replaced.ThreadID || replaced.ThreadID == first.ThreadID {
			t.Fatalf("kind %d: the replacement must be owed: %+v", kind, owed)
		}
		register(t, e, first.ID, replaced.ThreadID)
		if owed := unregistered(t, e); len(owed) != 0 {
			t.Fatalf("kind %d: the replacement is confirmed: %+v", kind, owed)
		}
	}
}

func TestOnlyFinishedThreadsAreOwed(t *testing.T) {
	f := newFakeDiscord(t, "g1")
	f.addChannel("chan1", ChannelKindText)
	e := testEnv(t, f, "chan1", ChannelKindText)
	task := createOK(t, e, baseCreate()).Task
	for _, test := range []struct {
		name string
		set  func(*Task)
		owed int
	}{
		{"no thread", func(t *Task) { t.ThreadID = "" }, 0},
		{"no first message", func(t *Task) { t.FirstMessageID = "" }, 0},
		{"still creating", func(t *Task) { t.State = StateCreating }, 0},
		{"closed", func(t *Task) { t.State = StateDone }, 1},
	} {
		if err := WithStore(e.Home, func(s *Store) (bool, error) {
			changed := task
			test.set(&changed)
			*s.FindByID(task.ID) = changed
			return true, nil
		}); err != nil {
			t.Fatal(err)
		}
		if owed := unregistered(t, e); len(owed) != test.owed {
			t.Errorf("%s: %d owed, want %d", test.name, len(owed), test.owed)
		}
	}
}
