package hometasks

import (
	"testing"
)

func TestAdoptAfterEdit(t *testing.T) {
	f := newFakeDiscord(t, "g")
	f.addChannel("c", ChannelKindForum)
	e := testEnv(t, f, "c", ChannelKindForum)
	a := createOK(t, e, baseCreate()).Task
	for _, state := range []string{StateCreating, StateOpen} {
		before := a
		before.State, before.ThreadID, before.FirstMessageID = state, "", ""
		if err := SaveStore(e.Home, &Store{Version: 1, Tasks: []Task{before}}); err != nil {
			t.Fatal(err)
		}
		title := "renamed"
		if _, err := Update(e, a.ID, UpdateInput{Title: &title}); err != nil {
			t.Fatal(err)
		}
		tickOK(t, e, nil)
		got := loadTask(t, e.Home, a.ID)
		if got.ThreadID != a.ThreadID || got.FirstMessageID != a.FirstMessageID {
			t.Errorf("%s: orphan not adopted", state)
		}
	}
}
