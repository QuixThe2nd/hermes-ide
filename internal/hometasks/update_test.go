package hometasks

import (
	"strings"
	"testing"
)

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
