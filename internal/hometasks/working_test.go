package hometasks

import (
	"net/http"
	"slices"
	"strings"
	"testing"
	"time"
)

// startWork creates a working task that should finish in two hours.
func startWork(t *testing.T, kind int) (*fakeDiscord, *Env, Task) {
	t.Helper()
	f := newFakeDiscord(t, "g1")
	f.addChannel("c", kind)
	e := testEnv(t, f, "c", kind)
	in := baseCreate()
	in.Type, in.Progress = TypeWorking, "Reading the sources"
	in.Wake = Wake{Kind: WakeCheckBy, CheckBy: future(2)}
	return f, e, createOK(t, e, in).Task
}

// tickAt runs the check at an hour offset from testNow.
func tickAt(t *testing.T, e *Env, hours float64) *TickResult {
	t.Helper()
	e.Now = testNow.Add(time.Duration(hours * float64(time.Hour)))
	return tickOK(t, e, nil)
}

func updateOK(t *testing.T, e *Env, id string, upd UpdateInput) Task {
	t.Helper()
	task, err := Update(e, id, upd)
	if err != nil {
		t.Fatal(err)
	}
	return *task
}

// workDisplay checks that Discord shows the task as saved, working and not
// asking for its owner, with these lines and without those.
func workDisplay(t *testing.T, f *fakeDiscord, e *Env, id string, lines, not []string) {
	t.Helper()
	task := loadTask(t, e.Home, id)
	if bad := shows(f, e, task); bad != nil {
		t.Errorf("display is stale: %q", bad)
	}
	if task.State != StateOpen {
		t.Errorf("state %s, want %s", task.State, StateOpen)
	}
	texts := []string{f.messages(task.ThreadID)[0].Content}
	if task.ChannelKind == ChannelKindText {
		texts = append(texts, f.messages(task.ChannelID)[0].Content)
	} else if tags := f.channel(task.ThreadID).AppliedTags; !slices.Equal(tags, []string{"tag-work"}) {
		t.Errorf("tags %v, want the Working tag", tags)
	}
	for _, text := range texts {
		for _, line := range append(lines, "** — working\n") {
			if !strings.Contains(text, line) {
				t.Errorf("%q is missing from %q", line, text)
			}
		}
		for _, line := range append(not, "eeds you", "check by") {
			if strings.Contains(text, line) {
				t.Errorf("%q must not be in %q", line, text)
			}
		}
	}
}

func TestWorkIsLateWithoutBlamingTheOwner(t *testing.T) {
	eachMode(t, func(t *testing.T, kind int) {
		f, e, task := startWork(t, kind)
		posts := func() []fakeMessage { return f.messages(task.ThreadID)[1:] }
		expected, late := "Expected to finish by "+zoned(future(2)), "Running late: was expected to finish by "+zoned(future(2))
		workDisplay(t, f, e, task.ID, []string{expected, "Progress: Reading the sources"}, []string{"Running late"})
		tickAt(t, e, 1.9)
		workDisplay(t, f, e, task.ID, []string{expected}, []string{"Running late"})

		// Late shows at once, and quietly for an hour.
		for _, hours := range []float64{2, 2.5, 2.98} {
			tickAt(t, e, hours)
			workDisplay(t, f, e, task.ID, []string{late, "Progress: Reading the sources"}, []string{"Expected to"})
		}
		if len(posts()) != 0 {
			t.Fatalf("being late posted %+v", posts())
		}

		// A new time takes it back.
		updateOK(t, e, task.ID, UpdateInput{CheckBy: ptr(future(4))})
		workDisplay(t, f, e, task.ID, []string{"Expected to finish by " + zoned(future(4))}, []string{"Running late", zoned(future(2))})
		tickAt(t, e, 4.5)
		if len(posts()) != 0 {
			t.Fatalf("the hour must start at the new time, got %+v", posts())
		}

		// Silence pings once per time.
		for i, next := range []string{future(8), ""} {
			missed := []string{future(4), future(8)}[i]
			for _, hours := range []float64{5 + 4*float64(i), 5.5 + 4*float64(i), 7 + 4*float64(i)} {
				tickAt(t, e, hours)
			}
			pings := posts()
			if len(pings) != i+1 {
				t.Fatalf("want %d stall pings, got %+v", i+1, pings)
			}
			ping := pings[i].Content
			for _, want := range []string{"<@owner-1>", "may have stalled", "I expected to finish it by " + zoned(missed)} {
				if !strings.Contains(ping, want) {
					t.Errorf("ping %q lacks %q", ping, want)
				}
			}
			if strings.Contains(ping, "eeds you") {
				t.Errorf("ping blames the owner: %q", ping)
			}
			workDisplay(t, f, e, task.ID, []string{"Running late: was expected to finish by " + zoned(missed)}, nil)
			if next != "" {
				updateOK(t, e, task.ID, UpdateInput{CheckBy: &next})
				workDisplay(t, f, e, task.ID, []string{"Expected to finish by " + zoned(next)}, []string{"Running late"})
			}
		}
	})
}

func TestProgressEditsTheOpeningPostOnly(t *testing.T) {
	eachMode(t, func(t *testing.T, kind int) {
		f, e, task := startWork(t, kind)
		var writes []string
		f.Before = func(_ http.ResponseWriter, method, path string, _ []byte) bool {
			if method != http.MethodGet {
				writes = append(writes, method+" "+path)
			}
			return false
		}
		updated := updateOK(t, e, task.ID, UpdateInput{Progress: ptr("  Writing\n the   report ")})
		if updated.Progress != "Writing the report" {
			t.Errorf("progress must be one line, got %q", updated.Progress)
		}
		workDisplay(t, f, e, task.ID, []string{"Progress: Writing the report\n"}, []string{"Reading the sources"})
		messages := 1
		if kind == ChannelKindText {
			messages = 2 // the channel message shows it too
		}
		if len(writes) != messages || slices.ContainsFunc(writes, func(w string) bool { return !strings.HasPrefix(w, "PATCH ") }) {
			t.Errorf("want %d message edits, got %v", messages, writes)
		}
		updateOK(t, e, task.ID, UpdateInput{Progress: ptr("")})
		workDisplay(t, f, e, task.ID, nil, []string{"Progress"})
	})
}

func TestAnyUpdateShowsTheWorkGoesOn(t *testing.T) {
	f, e, task := startWork(t, ChannelKindForum)
	tickAt(t, e, 2.75)
	updateOK(t, e, task.ID, UpdateInput{Progress: ptr("Almost there")})
	tickAt(t, e, 3.5)
	workDisplay(t, f, e, task.ID, []string{"Running late", "Almost there"}, nil)
	if got := len(f.messages(task.ThreadID)); got != 1 {
		t.Fatalf("there was an update 45 minutes ago, yet %d messages", got)
	}
	tickAt(t, e, 3.75)
	if got := len(f.messages(task.ThreadID)); got != 2 {
		t.Fatalf("an hour without an update must ping, got %d messages", got)
	}
	// Only a new time allows another ping.
	updateOK(t, e, task.ID, UpdateInput{Progress: ptr("Still there")})
	tickAt(t, e, 9)
	if got := len(f.messages(task.ThreadID)); got != 2 {
		t.Fatalf("the same time pinged again: %d messages", got)
	}
}

// Work that is created with a passed time says so at once, but it has not been
// silent for an hour.
func TestNewLateWorkIsNotStalled(t *testing.T) {
	f := newFakeDiscord(t, "g1")
	f.addChannel("c", ChannelKindForum)
	e := testEnv(t, f, "c", ChannelKindForum)
	in := baseCreate()
	in.Type, in.Wake = TypeWorking, Wake{Kind: WakeCheckBy, CheckBy: past(5)}
	task := createOK(t, e, in).Task
	late := []string{"Running late: was expected to finish by " + zoned(past(5))}
	workDisplay(t, f, e, task.ID, late, nil)
	tickAt(t, e, 0.5)
	workDisplay(t, f, e, task.ID, late, nil)
	if got := len(f.messages(task.ThreadID)); got != 1 {
		t.Fatalf("pinged after half an hour: %d messages", got)
	}
}

// A ping that was sent but not recorded must neither repeat nor hold up the
// outcome once an update has made it undue.
func TestUnrecordedStallPing(t *testing.T) {
	f, e, task := startWork(t, ChannelKindForum)
	tickAt(t, e, 3)
	editTask(t, e, task.ID, func(t *Task) {
		t.CheckByPinged = false
		t.AcquireClaim(t.wakeClaim("checkby"), e.Now)
	})
	updateOK(t, e, task.ID, UpdateInput{Progress: ptr("Going on")})
	tickAt(t, e, 4)
	if got := len(f.messages(task.ThreadID)); got != 2 {
		t.Fatalf("want the opening post and one ping, got %d messages", got)
	}
	editTask(t, e, task.ID, func(t *Task) {
		t.CheckByPinged = false
		t.AcquireClaim(t.wakeClaim("checkby"), e.Now)
	})
	updateOK(t, e, task.ID, UpdateInput{Progress: ptr("Done soon")})
	if _, err := Finish(e, task.ID, "green"); err != nil {
		t.Fatalf("a crashed ping holds up the outcome: %v", err)
	}
}

func TestQuestionAboutLateWork(t *testing.T) {
	f, e, task := startWork(t, ChannelKindForum)
	tickAt(t, e, 2)
	if _, err := reportNeed(t, e, task.ID, "Which branch?"); err != nil {
		t.Fatal(err)
	}
	asked := loadTask(t, e.Home, task.ID)
	if tags := f.channel(task.ThreadID).AppliedTags; asked.State != StateNeedsYou || !slices.Equal(tags, []string{"tag-needs"}) {
		t.Fatalf("a question needs the owner: %s, %v", asked.State, tags)
	}
	if post := f.messages(task.ThreadID)[0].Content; !strings.Contains(post, "Running late") {
		t.Errorf("the question hides that the work is late: %q", post)
	}
	updateOK(t, e, task.ID, UpdateInput{NeedsYou: ptr("")})
	workDisplay(t, f, e, task.ID, []string{"Running late"}, nil)
}

func TestClosedWorkShowsOnlyItsOutcome(t *testing.T) {
	eachMode(t, func(t *testing.T, kind int) {
		for _, state := range []string{StateDone, StateDropped} {
			f, e, task := startWork(t, kind)
			tickAt(t, e, 2)
			if err := closeAs(e, task.ID, state); err != nil {
				t.Fatal(err)
			}
			closed := loadTask(t, e.Home, task.ID)
			if bad := shows(f, e, closed); bad != nil {
				t.Errorf("%s: %q", state, bad)
			}
			for _, text := range []string{FirstPost(&closed), StarterMessage(&closed)} {
				if strings.Contains(text, "finish by") || strings.Contains(text, "Progress") || !strings.Contains(text, "** — "+state) {
					t.Errorf("%s shows %q", state, text)
				}
			}
		}
	})
}

func TestLongTextsKeepTheProgress(t *testing.T) {
	for name, lengthen := range lengthen {
		for _, late := range []bool{false, true} {
			task := textTask()
			task.Type, task.Wake, task.Late = TypeWorking, Wake{Kind: WakeCheckBy, CheckBy: future(2)}, late
			task.Progress = "Step 3 of 5: " + longText
			lengthen(task)
			for _, text := range []string{ClipMessage(FirstPost(task)), ClipMessage(StarterMessage(task))} {
				for _, want := range []string{"finish by " + zoned(future(2)) + "\n", "Progress: Step 3 of 5: ", "…\n"} {
					if !strings.Contains(text, want) {
						t.Errorf("long %s, late %v: lost %q", name, late, want)
					}
				}
				if strings.Contains(text, "Running late") != late {
					t.Errorf("long %s: late %v is not shown", name, late)
				}
			}
			ping := markedContent(StalledMessage(task), []string{"1"})
			if !strings.Contains(ping, zoned(future(2))) || !strings.Contains(ping, "may have stalled") {
				t.Errorf("long %s: ping lost its reason: %q", name, ping)
			}
		}
	}
}

func TestProgressNeedsAWorkingTask(t *testing.T) {
	f := newFakeDiscord(t, "g1")
	f.addChannel("c", ChannelKindForum)
	e := testEnv(t, f, "c", ChannelKindForum)
	task := createOK(t, e, baseCreate()).Task
	_, err := Update(e, task.ID, UpdateInput{Title: ptr("Changed"), Progress: ptr("Half way")})
	if err == nil || !strings.Contains(err.Error(), "progress") {
		t.Fatalf("want a refusal that names progress, got %v", err)
	}
	if after := loadTask(t, e.Home, task.ID); after.Title != task.Title || after.Progress != "" {
		t.Fatalf("a refused update changed the task: %+v", after)
	}
}

// An older build takes the finish time for a check-by time: it pings the owner
// and marks the task as needing them. It also drops the fields it lacks.
func TestWorkAfterAnOlderBuild(t *testing.T) {
	f, e, task := startWork(t, ChannelKindForum)
	olderBuildWrites(t, e, func(record map[string]any) {
		for _, field := range []string{"progress", "late", "reported_at"} {
			delete(record, field)
		}
		record["state"], record["check_by_pinged"] = StateNeedsYou, true
	})
	tickAt(t, e, 2.5)
	workDisplay(t, f, e, task.ID, []string{"Running late"}, []string{"Progress"})
}

// A forum gains the tag only when it is set up again. Until then a stale tag
// must not claim that the task needs its owner.
func TestWorkingTagArrivesLater(t *testing.T) {
	f, e, task := startWork(t, ChannelKindForum)
	delete(e.Channel.Tags, TagWorking)
	if _, err := reportNeed(t, e, task.ID, "Which branch?"); err != nil {
		t.Fatal(err)
	}
	updateOK(t, e, task.ID, UpdateInput{NeedsYou: ptr("")})
	if tags := f.channel(task.ThreadID).AppliedTags; len(tags) != 0 {
		t.Fatalf("answered, yet the thread has %v", tags)
	}
	e.Channel.Tags[TagWorking] = "tag-work"
	tickOK(t, e, nil)
	workDisplay(t, f, e, task.ID, nil, nil)
}
