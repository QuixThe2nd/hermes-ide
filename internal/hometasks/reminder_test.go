package hometasks

import "testing"

func TestReminderMovedBack(t *testing.T) {
	f := newFakeDiscord(t, "g1")
	f.addChannel("c", ChannelKindForum)
	e := testEnv(t, f, "c", ChannelKindForum)
	in := baseCreate()
	in.Wake.DueAt = past(1)
	a := createOK(t, e, in).Task
	tickOK(t, e, nil)
	for _, at := range []string{future(1), past(1), "2026-12-24T12:00:00+01:00"} {
		if _, err := Update(e, a.ID, UpdateInput{DueAt: &at}); err != nil {
			t.Fatal(err)
		}
		tickOK(t, e, nil)
	}
	msgs := f.messages(a.ThreadID)
	if len(msgs) != 3 || msgs[1].Nonce == msgs[2].Nonce {
		t.Fatalf("setting the original time again should fire once more: %+v", msgs[1:])
	}
}
