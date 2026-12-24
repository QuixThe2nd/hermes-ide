package hometasks

import (
	"fmt"
	"net/http"
	"regexp"
	"slices"
	"strings"
	"testing"
	"time"
)

// zoned is the markup that Discord shows in each reader's own time zone.
func zoned(stored string) string {
	at, err := time.Parse(time.RFC3339, stored)
	if err != nil {
		panic(err)
	}
	return fmt.Sprintf("<t:%d:f>", at.Unix())
}

func TestShownTimes(t *testing.T) {
	timed := func(typ string, wake Wake) *Task {
		task := textTask()
		task.Type, task.Wake = typ, wake
		return task
	}
	for stored, shown := range map[string]string{
		"2026-12-25T09:00:00Z":          "<t:1798189200:f>",
		"2026-12-25T10:00:00.750+01:00": "<t:1798189200:f>",
		// Saved by hand or by another build.
		"tomorrow at nine":     "tomorrow at nine",
		"2026-12-25 09:00":     "2026-12-25 09:00",
		"2026-12-25T9:00:00Z":  "2026-12-25T9:00:00Z",
		"2026-02-30T09:00:00Z": "2026-02-30T09:00:00Z",
	} {
		due := timed(TypeReminder, Wake{Kind: WakeDue, DueAt: stored})
		repeating := timed(TypeReminder, Wake{Kind: WakeDue, DueAt: stored, RepeatEverySeconds: 3600})
		waiting := timed(TypeWaiting, Wake{Kind: WakeCheckBy, CheckBy: stored})
		working := timed(TypeWorking, Wake{Kind: WakeCheckBy, CheckBy: stored})
		late := timed(TypeWorking, working.Wake)
		late.Late = true
		for _, m := range []struct{ text, want string }{
			{StarterMessage(due), " · reminder due " + shown + "\n"},
			{StarterMessage(repeating), " · reminder due " + shown + ", repeating\n"},
			{StarterMessage(waiting), " · check by " + shown + "\n"},
			{StarterMessage(working), "\nExpected to finish by " + shown + "\n"},
			{StarterMessage(late), "\nRunning late: was expected to finish by " + shown + "\n"},
			{FirstPost(working), "\nExpected to finish by " + shown + "\n"},
			{FirstPost(late), "\nRunning late: was expected to finish by " + shown + "\n"},
			{ReminderMessage(due, stored, true), "\n(was due " + shown + " — posted late after downtime)\n"},
			{NeedsYouMessage(waiting), "needs you: its check-by time (" + shown + ") passed."},
			{StalledMessage(late), "I expected to finish it by " + shown + ", and there has been no update"},
		} {
			if !strings.Contains(m.text, m.want) {
				t.Errorf("stored as %q: want %q in %q", stored, m.want, m.text)
			}
		}
	}
}

// timedTasks creates one task of each kind that has a time.
func timedTasks(t *testing.T, e *Env) map[string]Task {
	t.Helper()
	tasks := map[string]Task{}
	for name, wake := range map[string]Wake{
		"due":       {Kind: WakeDue, DueAt: future(1)},
		"repeating": {Kind: WakeDue, DueAt: future(1), RepeatEverySeconds: 24 * 3600},
		"check-by":  {Kind: WakeCheckBy, CheckBy: future(2)},
		"working":   {Kind: WakeCheckBy, CheckBy: future(2)},
	} {
		in := baseCreate()
		in.Title, in.Wake = "A "+name+" task", wake
		if name == "working" {
			in.Type = TypeWorking
		}
		tasks[name] = createOK(t, e, in).Task
	}
	return tasks
}

// onlyShownTimes checks the messages of a channel, and that people see no time
// as it is stored.
func onlyShownTimes(t *testing.T, f *fakeDiscord, channelID string, wants ...string) {
	t.Helper()
	var all string
	for _, m := range f.messages(channelID) {
		all += strings.TrimLeft(m.Content, markerRunes) + "\n\n"
	}
	for _, want := range wants {
		if !strings.Contains(all, want) {
			t.Errorf("want %q in %q", want, all)
		}
	}
	if raw := regexp.MustCompile(`\d{4}-\d\d-\d\dT\S*`).FindString(all); raw != "" {
		t.Errorf("%s is shown as stored: %q", raw, all)
	}
}

func TestDiscordShowsTimesInTheReadersZone(t *testing.T) {
	eachMode(t, func(t *testing.T, kind int) {
		f := newFakeDiscord(t, "g")
		f.addChannel("c", kind)
		e := testEnv(t, f, "c", kind)
		tasks := timedTasks(t, e)
		starters := []string{
			" · reminder due " + zoned(future(1)) + "\n", " · reminder due " + zoned(future(1)) + ", repeating\n",
			" · check by " + zoned(future(2)) + "\n", "\nExpected to finish by " + zoned(future(2)) + "\n",
		}
		if kind == ChannelKindForum {
			starters = nil
		}
		onlyShownTimes(t, f, "c", starters...)
		onlyShownTimes(t, f, tasks["working"].ThreadID, "\nExpected to finish by "+zoned(future(2))+"\n")

		result := tickAt(t, e, 4)
		if said := fmt.Sprint(result.Actions); strings.Contains(said, "<t:") {
			t.Errorf("tool results are not shown by Discord: %s", said)
		}
		wasDue := "(was due " + zoned(future(1)) + " — posted late"
		onlyShownTimes(t, f, "c")
		onlyShownTimes(t, f, tasks["due"].ThreadID, wasDue)
		onlyShownTimes(t, f, tasks["repeating"].ThreadID, wasDue)
		onlyShownTimes(t, f, tasks["check-by"].ThreadID, "its check-by time ("+zoned(future(2))+") passed")
		onlyShownTimes(t, f, tasks["working"].ThreadID,
			"\nRunning late: was expected to finish by "+zoned(future(2))+"\n", "I expected to finish it by "+zoned(future(2))+",")

		// The record keeps its own format.
		for name, task := range tasks {
			after := loadTask(t, e.Home, task.ID)
			if fmt.Sprint(after.Wake) != fmt.Sprint(task.Wake) {
				t.Errorf("%s: stored wake changed to %+v", name, after.Wake)
			}
			if after.Wake.Kind == WakeDue && after.LastPostedFor != future(1) {
				t.Errorf("%s: stored as posted for %q", name, after.LastPostedFor)
			}
		}
	})
}

func TestUnreadableStoredTimeIsShownAsItIs(t *testing.T) {
	eachMode(t, func(t *testing.T, kind int) {
		f := newFakeDiscord(t, "g")
		f.addChannel("c", kind)
		e := testEnv(t, f, "c", kind)
		tasks := timedTasks(t, e)
		for _, task := range tasks {
			editTask(t, e, task.ID, func(t *Task) {
				if t.Wake.Kind == WakeDue {
					t.Wake.DueAt = "next week"
				} else {
					t.Wake.CheckBy = "next week"
				}
			})
		}
		tickAt(t, e, 4)
		if post := f.messages(tasks["working"].ThreadID)[0].Content; !strings.Contains(post, "Expected to finish by next week\n") {
			t.Errorf("opening post: %q", post)
		}
		for name, task := range tasks {
			if bad := shows(f, e, loadTask(t, e.Home, task.ID)); bad != nil {
				t.Errorf("%s: %q", name, bad)
			}
		}
	})
}

// Text that people or the agent wrote can carry a time in Discord's markup.
func TestClippingKeepsTimesWhole(t *testing.T) {
	for name, clip := range map[string]func(string) string{
		"message":     ClipMessage,
		"ping":        func(s string) string { return markedContent(s, []string{"1", "2"}) },
		"title":       func(s string) string { return (&Task{Title: s}).shortTitle() },
		"thread name": func(s string) string { return ThreadName(&Task{Title: s}) },
		"cause":       func(s string) string { return causesText([]Fault{{Cause: s}, {Cause: s}}) },
		"progress": func(s string) string {
			return StarterMessage(&Task{Type: TypeWorking, State: StateOpen, Progress: s})
		},
	} {
		for _, mark := range []string{"<t:1798189200:f>", "<t:-86400>"} {
			kept, dropped := 0, 0
			for before := range MaxMessageChars + 1 {
				text := clip(strings.Repeat("x", before) + mark + strings.Repeat("y", MaxMessageChars))
				rest := strings.ReplaceAll(text, mark, "")
				if strings.Contains(rest, "<t") || strings.Contains(rest, "<…") || strings.Contains(rest, "<\n") {
					t.Fatalf("%s: %s is cut after %d characters: %.60q", name, mark, before, rest[strings.Index(rest, "<"):])
				}
				if rest == text {
					dropped++
				} else {
					kept++
				}
			}
			if kept == 0 || dropped == 0 {
				t.Errorf("%s: %s was kept %d times and dropped %d times", name, mark, kept, dropped)
			}
		}
	}
	// What only looks like a time is cut where the room ends.
	for _, text := range []string{"a < b ", "<t:soon:f> "} {
		if got := truncate(strings.Repeat(text, 50), 100, "…"); len([]rune(got)) < 98 {
			t.Errorf("%q lost more than it had to: %q", text, got)
		}
	}
}

// An older build posted a ping with the time as stored, and stopped before it
// saved that. The nonces are the ones it posted with.
func TestOlderPingIsRecognised(t *testing.T) {
	for name, tc := range map[string]struct {
		typ         string
		wake        Wake
		claim, sent string
		nonce       string
		saved       func(Task) bool
	}{
		"late reminder": {TypeReminder, Wake{Kind: WakeDue, DueAt: past(2)}, "reminder:2026-12-24T10:00:00Z",
			"<@owner-1> ⏰ **Reminder: Check the build**\n(was due 2026-12-24T10:00:00Z — posted late after downtime)\n",
			"14c205aa7b2581d575644777", func(t Task) bool { return t.LastPostedFor == past(2) }},
		"check-by": {TypeWaiting, Wake{Kind: WakeCheckBy, CheckBy: past(2)}, "checkby",
			"<@owner-1> 🔔 **Check the build** needs you: its check-by time (2026-12-24T10:00:00Z) passed.\n",
			"307a9f1b261c847267c132f0", func(t Task) bool { return t.CheckByPinged }},
		"stalled work": {TypeWorking, Wake{Kind: WakeCheckBy, CheckBy: past(2)}, "checkby",
			"<@owner-1> ⚠️ **Check the build** may have stalled. I expected to finish it by 2026-12-24T10:00:00Z, and there has been no update for an hour.",
			"307a9f1b261c847267c132f0", func(t Task) bool { return t.CheckByPinged }},
	} {
		for _, stopped := range []string{"killed", "answer lost"} {
			t.Run(name+"/"+stopped, func(t *testing.T) {
				eachMode(t, func(t *testing.T, kind int) {
					f := newFakeDiscord(t, "g")
					f.addChannel("c", kind)
					e := testEnv(t, f, "c", kind)
					in := baseCreate()
					in.Type, in.Wake = tc.typ, tc.wake
					task := createOK(t, e, in).Task
					const id = "t0123456789abcdef"
					editTask(t, e, task.ID, func(t *Task) {
						t.ID, t.CreatedAt, t.ReportedAt = id, past(5), ""
						if stopped == "killed" { // it could not release its claim
							t.Claims = map[string]Claim{tc.claim: {Nonce: tc.nonce, At: past(1)}}
						}
					})
					old := deliveryMarker(tc.nonce) + tc.sent
					f.mu.Lock()
					thread := f.channels[task.ThreadID]
					thread.Messages = append(thread.Messages, fakeMessage{ID: "older", Content: old})
					f.mu.Unlock()

					for hours := range 2 {
						tickAt(t, e, float64(hours))
						if got := f.messages(task.ThreadID)[1:]; len(got) != 1 || got[0].Content != old {
							t.Fatalf("want the older ping alone, got %+v", got)
						}
					}
					if after := loadTask(t, e.Home, id); !tc.saved(after) || after.Claims != nil {
						t.Errorf("the older ping is not recorded: %+v", after)
					}
				})
			})
		}
	}
}

// Tasks that an older build displayed get the new wording by one quiet edit.
func TestOpenTasksAreEditedOnce(t *testing.T) {
	eachMode(t, func(t *testing.T, kind int) {
		f := newFakeDiscord(t, "g")
		f.addChannel("c", kind)
		e := testEnv(t, f, "c", kind)
		finished := timedTasks(t, e)["working"]
		if err := closeAs(e, finished.ID, StateDone); err != nil {
			t.Fatal(err)
		}
		tasks := timedTasks(t, e)
		older := strings.NewReplacer(zoned(future(1)), future(1), zoned(future(2)), future(2)).Replace
		f.mu.Lock()
		for _, ch := range f.channels {
			for i := range ch.Messages {
				ch.Messages[i].Content = older(ch.Messages[i].Content)
			}
		}
		f.mu.Unlock()
		if err := WithStore(e.Home, func(s *Store) (bool, error) {
			for _, task := range s.OpenTasks() {
				task.Shown[showPost] = ActionNonce(task.FirstMessageID, older(FirstPost(task)))
				if kind == ChannelKindText {
					task.Shown[showStarter] = ActionNonce(task.StarterMessageID, older(StarterMessage(task)))
				}
			}
			return true, nil
		}); err != nil {
			t.Fatal(err)
		}

		var writes, want []string
		f.Before = func(_ http.ResponseWriter, method, path string, body []byte) bool {
			if method != http.MethodGet {
				writes = append(writes, method+" "+path)
				if !strings.Contains(string(body), `"allowed_mentions":{"parse":[]}`) {
					t.Errorf("%s %s may ping: %s", method, path, body)
				}
			}
			return false
		}
		open, err := LoadStore(e.Home)
		if err != nil {
			t.Fatal(err)
		}
		for _, task := range open.OpenTasks() {
			if kind == ChannelKindText {
				want = append(want, "PATCH /channels/c/messages/"+task.StarterMessageID)
			}
			if task.Type == TypeWorking {
				want = append(want, "PATCH /channels/"+task.ThreadID+"/messages/"+task.FirstMessageID)
			}
		}
		tickOK(t, e, nil)
		slices.Sort(writes)
		slices.Sort(want)
		if !slices.Equal(writes, want) {
			t.Errorf("the new wording took\n%v, want\n%v", writes, want)
		}
		for name, task := range tasks {
			if bad := shows(f, e, loadTask(t, e.Home, task.ID)); bad != nil {
				t.Errorf("%s: %q", name, bad)
			}
			onlyShownTimes(t, f, task.ThreadID)
		}
		onlyShownTimes(t, f, "c")
		writes = nil
		tickOK(t, e, nil)
		if len(writes) != 0 {
			t.Errorf("edited again: %v", writes)
		}
	})
}

// The conversation is seeded for the agent, which reads the record's times and
// not Discord's markup.
func TestSeededOpeningKeepsStoredTimes(t *testing.T) {
	eachMode(t, func(t *testing.T, kind int) {
		_, e, task := startWork(t, kind)
		for stored, want := range map[string]string{
			future(2): future(2), "2026-12-24T15:00:00+01:00": future(2), "next week": "next week",
		} {
			editTask(t, e, task.ID, func(t *Task) { t.Wake.CheckBy = stored })
			owed := unregistered(t, e)
			if len(owed) != 1 || !strings.Contains(owed[0].OpeningText, "\nExpected to finish by "+want+"\n") {
				t.Errorf("stored as %q: want %q in %+v", stored, want, owed)
			}
		}
	})
}
