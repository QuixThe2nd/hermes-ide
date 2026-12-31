package hometasks

import "testing"

func TestDropUnconfirmedThread(t *testing.T) {
	for _, kind := range []int{ChannelKindForum, ChannelKindText} {
		for _, landed := range []bool{true, false} {
			f := newFakeDiscord(t, "g")
			f.addChannel("c", kind)
			e := testEnv(t, f, "c", kind)
			other := createOK(t, e, baseCreate()).Task
			a := createOK(t, e, baseCreate()).Task
			thread := a.ThreadID
			if !landed {
				f.deleteChannel(thread)
			}
			// The thread POST response never reached the store.
			a.State, a.ThreadID, a.FirstMessageID = StateCreating, "", ""
			if err := SaveStore(e.Home, &Store{Version: 1, Tasks: []Task{other, a}}); err != nil {
				t.Fatal(err)
			}
			before := len(f.channels)
			for range 2 {
				if _, err := Drop(e, a.ID, "cancelled"); err != nil {
					t.Fatal(err)
				}
			}
			got := loadTask(t, e.Home, a.ID)
			if got.State != StateDropped || len(f.channels) != before || f.channel(other.ThreadID).Archived {
				t.Errorf("kind %d: drop created a thread or closed the wrong task", kind)
			}
			if landed && (!f.channel(thread).Archived || got.ThreadID != thread) {
				t.Errorf("kind %d: orphan %s left behind", kind, thread)
			}
		}
	}
}
