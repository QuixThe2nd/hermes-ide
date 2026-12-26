package hometasks

import (
	"strings"
	"testing"
	"time"
)

// A task saved with an interval shorter than the checks keeps working: each
// check posts the latest reminder that is due, and other fields can change.
func TestRepeatFasterThanTheChecks(t *testing.T) {
	f, e := legacyEnv(t)
	in := baseCreate()
	in.Wake.DueAt = past(1)
	id := createOK(t, e, in).Task.ID
	editTask(t, e, id, func(task *Task) { task.Wake.RepeatEverySeconds = 7 })
	change := func(seconds int64) error {
		title := "Renamed"
		_, err := Update(e, id, UpdateInput{RepeatEverySeconds: &seconds, Title: &title})
		return err
	}
	pings := func() int { return len(f.messages(loadTask(t, e.Home, id).ThreadID)) - 1 }
	for n := 1; n <= 3; n++ {
		tickOK(t, e, nil)
		if got := pings(); got != n {
			t.Fatalf("check %d: %d reminders in all", n, got)
		}
		e.Now = e.Now.Add(time.Minute)
	}
	for _, seconds := range []int64{-1, 1, 7, 59} {
		if err := change(seconds); err == nil || !strings.Contains(err.Error(), "at least 60 seconds") {
			t.Errorf("change to %d s: %v", seconds, err)
		}
	}
	task := loadTask(t, e.Home, id)
	if task.Wake.RepeatEverySeconds != 7 || task.Title != in.Title {
		t.Errorf("a refused change was saved: %+v", task)
	}
	what := "the evening build"
	if _, err := Update(e, id, UpdateInput{What: &what}); err != nil {
		t.Errorf("another field: %v", err)
	}
	for _, seconds := range []int64{60, 0} {
		if err := change(seconds); err != nil || loadTask(t, e.Home, id).Wake.RepeatEverySeconds != seconds {
			t.Errorf("change to %d s: %v", seconds, err)
		}
	}
}

func TestRejectMismatchedWakeEdit(t *testing.T) {
	when := future(1)
	repeat := int64(60)
	checkpoint := Wake{Kind: WakeCheckBy, CheckBy: future(2)}
	for _, tc := range []struct {
		field  string
		wake   Wake
		change UpdateInput
	}{
		{"due_at", checkpoint, UpdateInput{DueAt: &when}},
		{"repeat_every_seconds", checkpoint, UpdateInput{RepeatEverySeconds: &repeat}},
		{"check_by", baseCreate().Wake, UpdateInput{CheckBy: &when}},
	} {
		f := newFakeDiscord(t, "g")
		f.addChannel("c", ChannelKindForum)
		e := testEnv(t, f, "c", ChannelKindForum)
		in := baseCreate()
		in.Wake = tc.wake
		a := createOK(t, e, in).Task
		tc.change.Title = &when
		if _, err := Update(e, a.ID, tc.change); err == nil || !strings.Contains(err.Error(), tc.field) || loadTask(t, e.Home, a.ID).Title != a.Title {
			t.Errorf("%s on %s: %v", tc.field, tc.wake.Kind, err)
		}
	}
}
