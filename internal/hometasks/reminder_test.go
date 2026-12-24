package hometasks

import (
	"fmt"
	"strings"
	"testing"
	"time"
)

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

// A new interval counts from the change: slots it would have had before then
// were never scheduled. One that was, and is still owed, is delivered once.
func TestRepeatChangedAfterDueTime(t *testing.T) {
	const minute, hour = int64(60), int64(3600)
	for _, tc := range []struct {
		name      string
		due       string
		before    int64
		after     []int64
		delivered bool   // before the change, which is at 12:00
		pings     string // when each came, and "<" the slot it names when late
	}{
		{"turned on after delivery", "08:30", 0, []int64{hour}, true, "12:00<08:30 12:30 13:30"},
		{"turned on while owed", "08:30", 0, []int64{hour}, false, "12:00<08:30 12:30 13:30"},
		{"shortened after delivery", "10:59", hour, []int64{25 * minute}, true, "12:00 12:14 12:39 13:04 13:29 13:54"},
		{"shortened while owed", "10:59", hour, []int64{25 * minute}, false, "12:00 12:14 12:39 13:04 13:29 13:54"},
		{"lengthened after delivery", "09:55", 10 * minute, []int64{2 * hour}, true, "12:00 13:55"},
		{"lengthened while owed", "10:05", 10 * minute, []int64{2 * hour}, false, "12:00 12:05"},
		{"turned off after delivery", "08:30", hour, []int64{0}, true, "12:00<11:30"},
		{"turned off while owed", "08:30", hour, []int64{0}, false, "12:00<11:30"},
		{"turned off and on again", "08:30", hour, []int64{0, hour}, true, "12:00<11:30 12:30 13:30"},
		{"changed twice while owed", "08:30", 0, []int64{25 * minute, hour}, false, "12:00<08:30 12:30 13:30"},
		{"unchanged while owed", "08:30", hour, []int64{hour}, false, "12:00<11:30 12:30 13:30"},
		{"turned on before the due time", "12:40", 0, []int64{hour}, true, "12:40 13:40"},
		{"turned on in the due second", "12:00", 0, []int64{hour}, true, "12:00 13:00 14:00"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := newFakeDiscord(t, "g")
			f.addChannel("c", ChannelKindForum)
			e := testEnv(t, f, "c", ChannelKindForum)
			in := baseCreate()
			in.Wake.DueAt, in.Wake.RepeatEverySeconds = "2026-12-24T"+tc.due+":00Z", tc.before
			task := createOK(t, e, in).Task
			var pings []string
			tick := func() {
				seen := len(f.messages(task.ThreadID))
				tickOK(t, e, nil)
				for _, m := range f.messages(task.ThreadID)[seen:] {
					ping := e.Now.Format("15:04")
					if _, shown, late := strings.Cut(m.Content, "was due <t:"); late {
						var slot int64
						if _, err := fmt.Sscanf(shown, "%d:f>", &slot); err != nil {
							t.Fatal(err)
						}
						ping += "<" + time.Unix(slot, 0).UTC().Format("15:04")
					}
					pings = append(pings, ping)
				}
			}
			if tc.delivered {
				tick()
			}
			for _, repeat := range tc.after {
				if _, err := Update(e, task.ID, UpdateInput{RepeatEverySeconds: &repeat}); err != nil {
					t.Fatal(err)
				}
			}
			for range 121 { // a tick a minute until 14:00
				tick()
				e.Now = e.Now.Add(time.Minute)
			}
			if got := strings.Join(pings, " "); got != tc.pings {
				t.Errorf("pinged at %s, want %s", got, tc.pings)
			}
		})
	}
}

// The post landed but its answer was lost, and then the interval changed.
func TestRepeatChangedDuringDelivery(t *testing.T) {
	f := newFakeDiscord(t, "g")
	f.addChannel("c", ChannelKindForum)
	e := testEnv(t, f, "c", ChannelKindForum)
	task := createOK(t, e, dueCreate()).Task
	f.EatPostResponse = true
	if _, err := Tick(e, nil); err != nil {
		t.Fatal(err)
	}
	f.EatPostResponse = false
	repeat := int64(7 * 60)
	if _, err := Update(e, task.ID, UpdateInput{RepeatEverySeconds: &repeat}); err != nil {
		t.Fatal(err)
	}
	tickOK(t, e, nil)
	tickOK(t, e, nil)
	if msgs := f.messages(task.ThreadID); len(msgs) != 2 {
		t.Errorf("want the first post and one ping, got %+v", msgs)
	}
}

// A task still waiting for its thread owes its reminder all the same.
func TestRepeatChangedBeforeThreadExists(t *testing.T) {
	task := reminderTask(past(2), 0)
	task.State = StateCreating
	task.setRepeat(3600, testNow.Add(10*time.Minute))
	task.State = StateOpen
	due, slot, _ := ReminderDue(task, testNow.Add(10*time.Minute))
	if !due || slot.Format(time.RFC3339) != past(2) {
		t.Errorf("want the reminder of %s still owed, got due=%v for %s", past(2), due, slot)
	}
}
