package hometasks

import (
	"strings"
	"testing"
	"time"
)

// createOK runs a Create that must succeed.
func createOK(t *testing.T, e *Env, in CreateInput) *CreateResult {
	t.Helper()
	res, err := Create(e, in)
	if err != nil {
		t.Fatalf("create: %v", err)
	}
	return res
}

func tickOK(t *testing.T, e *Env, jobs map[string]JobFacts) *TickResult {
	t.Helper()
	res, err := Tick(e, jobs)
	if err != nil {
		t.Fatalf("tick: %v", err)
	}
	if len(res.Errors) != 0 {
		t.Fatalf("tick errors: %v", res.Errors)
	}
	return res
}

func loadTask(t *testing.T, home, id string) Task {
	t.Helper()
	store, err := LoadStore(home)
	if err != nil {
		t.Fatal(err)
	}
	task := store.FindByID(id)
	if task == nil {
		t.Fatalf("task %q not in store", id)
	}
	return *task
}

func TestCreateForum(t *testing.T) {
	f := newFakeDiscord(t, "g1")
	f.addChannel("chan1", ChannelKindForum)
	e := testEnv(t, f, "chan1", ChannelKindForum)

	res := createOK(t, e, baseCreate())
	if res.Task.State != StateOpen {
		t.Fatalf("state: %s", res.Task.State)
	}
	if res.Task.ThreadID == "" || res.Task.FirstMessageID == "" {
		t.Fatalf("thread + first message must be recorded: %+v", res.Task)
	}
	if !strings.Contains(res.ThreadURL, res.Task.ThreadID) {
		t.Fatalf("thread url: %q", res.ThreadURL)
	}
	thread := f.channel(res.Task.ThreadID)
	if thread == nil {
		t.Fatal("thread not created on the fake")
	}
	if !strings.Contains(thread.Name, "Check the build") {
		t.Fatalf("thread name: %q", thread.Name)
	}
	if len(thread.AppliedTags) != 1 || thread.AppliedTags[0] != "tag-rem" {
		t.Fatalf("reminder tag must be applied: %v", thread.AppliedTags)
	}
	msgs := f.messages(res.Task.ThreadID)
	if len(msgs) != 1 || !strings.Contains(msgs[0].Content, res.Task.ID) {
		t.Fatalf("first post must carry the task id: %+v", msgs)
	}
}

func TestCreateText(t *testing.T) {
	f := newFakeDiscord(t, "g1")
	f.addChannel("chan1", ChannelKindText)
	e := testEnv(t, f, "chan1", ChannelKindText)

	res := createOK(t, e, baseCreate())
	task := res.Task
	if task.StarterMessageID == "" || task.ThreadID == "" {
		t.Fatalf("text mode needs starter message + thread: %+v", task)
	}
	starter := f.messages("chan1")
	if len(starter) != 1 || starter[0].ID != task.StarterMessageID {
		t.Fatalf("starter message: %+v", starter)
	}
	thread := f.channel(task.ThreadID)
	if thread == nil || thread.ThreadOf != task.StarterMessageID {
		t.Fatalf("thread must hang off the starter message: %+v", thread)
	}
	if !strings.Contains(f.messages(task.ThreadID)[0].Content, task.ID) {
		t.Fatal("first post must land inside the thread")
	}
}

func TestCreateWakelessRefused(t *testing.T) {
	f := newFakeDiscord(t, "g1")
	f.addChannel("chan1", ChannelKindForum)
	e := testEnv(t, f, "chan1", ChannelKindForum)
	in := baseCreate()
	in.Wake = Wake{}
	if _, err := Create(e, in); err == nil {
		t.Fatal("wakeless create must be refused")
	}
	store, err := LoadStore(e.Home)
	if err != nil {
		t.Fatal(err)
	}
	if len(store.Tasks) != 0 {
		t.Fatal("a refused create must leave no record")
	}
}

func TestCreateDiscordDownLeavesCreatingForTickResume(t *testing.T) {
	f := newFakeDiscord(t, "g1")
	e := testEnv(t, f, "chan1", ChannelKindForum) // channel missing from fake → 404
	if _, err := Create(e, baseCreate()); err == nil {
		t.Fatal("create with Discord down must fail")
	}
	store, _ := LoadStore(e.Home)
	if len(store.Tasks) != 1 || store.Tasks[0].State != StateCreating {
		t.Fatalf("record must stay 'creating' for resume: %+v", store.Tasks)
	}
	// Discord recovers: the tick builds the display and opens the task.
	f.addChannel("chan1", ChannelKindForum)
	tickOK(t, e, nil)
	task := loadTask(t, e.Home, store.Tasks[0].ID)
	if task.State != StateOpen || task.ThreadID == "" {
		t.Fatalf("tick must resume creation: %+v", task)
	}
	if owed := unregistered(t, e); len(owed) != 1 || owed[0].ThreadID != task.ThreadID {
		t.Fatalf("resume must queue the new thread for session seeding: %+v", owed)
	}
}

func TestCrashBetweenThreadCreateAndSaveAdopts(t *testing.T) {
	f := newFakeDiscord(t, "g1")
	f.addChannel("chan1", ChannelKindForum)
	e := testEnv(t, f, "chan1", ChannelKindForum)

	// Plant a record stuck in "creating" whose thread ALREADY exists on
	// Discord (crash between the Discord create and our save).
	in := baseCreate()
	in.ID = "tcrash00000000001"
	now := e.now().Format(time.RFC3339)
	stuck := Task{ID: in.ID, Title: in.Title, Type: in.Type, What: in.What,
		HearBack: in.HearBack, StopCondition: in.StopCondition, Wake: in.Wake,
		State: StateCreating, ChannelID: "chan1", ChannelKind: ChannelKindForum,
		CreatedAt: now, UpdatedAt: now}
	if err := WithStore(e.Home, func(s *Store) (bool, error) {
		s.Tasks = append(s.Tasks, stuck)
		return true, nil
	}); err != nil {
		t.Fatal(err)
	}
	orphan := &Task{ID: in.ID, Title: in.Title, Type: in.Type, State: StateOpen}
	f.mu.Lock()
	f.channels["th-orphan"] = &fakeChannel{ID: "th-orphan", Name: ThreadName(orphan),
		Type: 11, ParentID: "chan1"}
	f.channels["th-orphan"].Messages = []fakeMessage{{ID: "first", Content: FirstPost(orphan)}}
	f.mu.Unlock()

	tickOK(t, e, nil)
	task := loadTask(t, e.Home, in.ID)
	if task.ThreadID != "th-orphan" {
		t.Fatalf("tick must adopt the orphan thread, got %q", task.ThreadID)
	}
	if task.FirstMessageID != "first" || len(f.messages(task.ThreadID)) != 1 {
		t.Fatal("adoption must retain the original first post")
	}
	// Exactly one thread total — no duplicate.
	f.mu.Lock()
	count := 0
	for _, ch := range f.channels {
		if ch.ParentID == "chan1" {
			count++
		}
	}
	f.mu.Unlock()
	if count != 1 {
		t.Fatalf("adoption must not create a second thread, found %d", count)
	}
}

func TestTickReminderExactlyOnce(t *testing.T) {
	f := newFakeDiscord(t, "g1")
	f.addChannel("chan1", ChannelKindForum)
	e := testEnv(t, f, "chan1", ChannelKindForum)
	in := baseCreate()
	in.Wake.DueAt = past(1)
	res := createOK(t, e, in)
	threadID := res.Task.ThreadID

	tickOK(t, e, nil)
	msgs := f.messages(threadID)
	if len(msgs) != 2 { // first post + reminder
		t.Fatalf("want first post + one reminder, got %d messages", len(msgs))
	}
	if !strings.Contains(msgs[1].Content, "<@owner-1>") {
		t.Fatalf("reminder must ping the owner: %q", msgs[1].Content)
	}
	tickOK(t, e, nil)
	if n := len(f.messages(threadID)); n != 2 {
		t.Fatalf("second tick must not re-post, got %d messages", n)
	}
	if task := loadTask(t, e.Home, res.Task.ID); task.LastPostedFor == "" {
		t.Fatal("watermark must be recorded")
	}
}

func TestFailedReminderPostRetriesNextTick(t *testing.T) {
	f := newFakeDiscord(t, "g1")
	f.addChannel("chan1", ChannelKindForum)
	e := testEnv(t, f, "chan1", ChannelKindForum)
	in := baseCreate()
	in.Wake.DueAt = past(1)
	res := createOK(t, e, in)
	threadID := res.Task.ThreadID

	// Discord cleanly refuses the reminder post. The failure must NOT hold
	// the claim for the TTL — the very next tick retries.
	f.FailPosts = 1
	first, err := Tick(e, nil)
	if err != nil {
		t.Fatal(err)
	}
	if len(first.Errors) == 0 {
		t.Fatal("failed post must surface as a tick error")
	}
	if n := len(f.messages(threadID)); n != 1 {
		t.Fatalf("failed post must not store a message, got %d", n)
	}
	tickOK(t, e, nil)
	if n := len(f.messages(threadID)); n != 2 {
		t.Fatalf("next tick must retry the failed reminder, got %d messages", n)
	}
	if task := loadTask(t, e.Home, res.Task.ID); task.LastPostedFor == "" {
		t.Fatal("retried reminder must record the watermark")
	}
}

func TestFailedFinishPostRetriesImmediately(t *testing.T) {
	f := newFakeDiscord(t, "g1")
	f.addChannel("chan1", ChannelKindForum)
	e := testEnv(t, f, "chan1", ChannelKindForum)
	res := createOK(t, e, baseCreate())

	f.FailPosts = 1
	if _, err := Finish(e, res.Task.ID, "all good"); err == nil {
		t.Fatal("finish must report the failed close post")
	}
	if task := loadTask(t, e.Home, res.Task.ID); task.State == StateDone {
		t.Fatal("a failed close post must leave the task open")
	}
	// Immediate retry must not be blocked by the failed attempt's claim.
	if _, err := Finish(e, res.Task.ID, "all good"); err != nil {
		t.Fatalf("retry after a failed close post must not be claim-blocked: %v", err)
	}
	if task := loadTask(t, e.Home, res.Task.ID); task.State != StateDone {
		t.Fatalf("retried finish must close the task: %+v", task)
	}
}

func TestCreateClipsLongFirstPost(t *testing.T) {
	f := newFakeDiscord(t, "g1")
	f.addChannel("chan1", ChannelKindForum)
	e := testEnv(t, f, "chan1", ChannelKindForum)
	in := baseCreate()
	in.What = strings.Repeat("very long detail ", 400) // ~6800 chars
	res := createOK(t, e, in)
	msgs := f.messages(res.Task.ThreadID)
	if len(msgs) != 1 {
		t.Fatalf("first post must exist: %+v", msgs)
	}
	if got := len([]rune(msgs[0].Content)); got > MaxMessageChars {
		t.Fatalf("posted content over Discord's %d-char limit: %d", MaxMessageChars, got)
	}
	if !strings.Contains(msgs[0].Content, res.Task.ID) {
		t.Fatal("clipping lost the task ID")
	}
	if !strings.Contains(msgs[0].Content, "full text in the task record") {
		t.Fatal("a clipped post must point at the record for the full text")
	}
	if task := loadTask(t, e.Home, res.Task.ID); task.What != in.What {
		t.Fatal("the record must keep the full text — only the display clips")
	}
}

func TestTickReminderCrashAfterSendHeals(t *testing.T) {
	f := newFakeDiscord(t, "g1")
	f.addChannel("chan1", ChannelKindForum)
	e := testEnv(t, f, "chan1", ChannelKindForum)
	in := baseCreate()
	in.Wake.DueAt = past(1)
	res := createOK(t, e, in)
	threadID := res.Task.ThreadID

	// Discord stores the reminder but the response dies (crash-after-send).
	f.EatPostResponse = true
	first, err := Tick(e, nil)
	if err != nil {
		t.Fatal(err)
	}
	if len(first.Errors) == 0 {
		t.Fatal("eaten response must surface as a tick error")
	}
	if n := len(f.messages(threadID)); n != 2 {
		t.Fatalf("message must be stored server-side, got %d", n)
	}
	// Next tick: nonce scan finds the stored message; no second post.
	f.EatPostResponse = false
	tickOK(t, e, nil)
	if n := len(f.messages(threadID)); n != 2 {
		t.Fatalf("self-heal must not duplicate the post, got %d", n)
	}
	if task := loadTask(t, e.Home, res.Task.ID); task.LastPostedFor == "" {
		t.Fatal("healed tick must record the watermark")
	}
}

func TestTickJobFaultPingOnceThenQuietRecovery(t *testing.T) {
	f := newFakeDiscord(t, "g1")
	f.addChannel("chan1", ChannelKindForum)
	e := testEnv(t, f, "chan1", ChannelKindForum)
	in := baseCreate()
	in.Wake = Wake{Kind: WakeExistingJob, JobID: "job-1"}
	res := createOK(t, e, in)
	threadID := res.Task.ThreadID

	broken := map[string]JobFacts{"job-1": {Exists: true, Enabled: true, Paused: true,
		State: "paused", Kind: "interval"}}
	tickOK(t, e, broken)
	if task := loadTask(t, e.Home, res.Task.ID); task.State != StateBroken {
		t.Fatalf("paused job must break the task: %+v", task)
	}
	if n := len(f.messages(threadID)); n != 2 {
		t.Fatalf("want first post + one fault ping, got %d", n)
	}
	// Same fault again: no repeat ping.
	tickOK(t, e, broken)
	if n := len(f.messages(threadID)); n != 2 {
		t.Fatalf("same fault must not re-ping, got %d messages", n)
	}
	// Recovery: quiet — state returns to open, nothing posted.
	tickOK(t, e, map[string]JobFacts{"job-1": healthyJob()})
	if n := len(f.messages(threadID)); n != 2 {
		t.Fatalf("recovery must be quiet, got %d messages", n)
	}
	task := loadTask(t, e.Home, res.Task.ID)
	if task.State != StateOpen || task.FaultKey != "" {
		t.Fatalf("recovery must clear the fault: %+v", task)
	}
	// A NEW fault pings again.
	tickOK(t, e, map[string]JobFacts{"job-1": {Exists: false}})
	if n := len(f.messages(threadID)); n != 3 {
		t.Fatalf("a distinct fault must ping, got %d messages", n)
	}
	// After recovery, a repeat of an earlier incident deserves a new ping.
	tickOK(t, e, map[string]JobFacts{"job-1": healthyJob()})
	tickOK(t, e, broken)
	tickOK(t, e, broken)
	if n := len(f.messages(threadID)); n != 4 {
		t.Fatalf("new pause incident was suppressed: %d messages", n)
	}
}

func TestTickHealthyJobPostsNothing(t *testing.T) {
	f := newFakeDiscord(t, "g1")
	f.addChannel("chan1", ChannelKindForum)
	e := testEnv(t, f, "chan1", ChannelKindForum)
	in := baseCreate()
	in.Wake = Wake{Kind: WakeExistingJob, JobID: "job-1"}
	res := createOK(t, e, in)
	tickOK(t, e, map[string]JobFacts{"job-1": healthyJob()})
	if n := len(f.messages(res.Task.ThreadID)); n != 1 {
		t.Fatalf("healthy job must post nothing, got %d messages", n)
	}
}

func TestTickCheckByNeedsYou(t *testing.T) {
	f := newFakeDiscord(t, "g1")
	f.addChannel("chan1", ChannelKindForum)
	e := testEnv(t, f, "chan1", ChannelKindForum)
	in := baseCreate()
	in.Type = TypeWaiting
	in.Wake = Wake{Kind: WakeCheckBy, CheckBy: past(1)}
	res := createOK(t, e, in)
	tickOK(t, e, nil)
	task := loadTask(t, e.Home, res.Task.ID)
	if task.State != StateNeedsYou || !task.CheckByPinged {
		t.Fatalf("check-by must mark needs_you once: %+v", task)
	}
	msgs := f.messages(res.Task.ThreadID)
	if len(msgs) != 2 || !strings.Contains(msgs[1].Content, "<@owner-1>") {
		t.Fatalf("needs-you must ping once: %+v", msgs)
	}
	tickOK(t, e, nil)
	if n := len(f.messages(res.Task.ThreadID)); n != 2 {
		t.Fatalf("needs-you never re-pings, got %d", n)
	}
}

func TestTickReopensArchivedThread(t *testing.T) {
	f := newFakeDiscord(t, "g1")
	f.addChannel("chan1", ChannelKindForum)
	e := testEnv(t, f, "chan1", ChannelKindForum)
	res := createOK(t, e, baseCreate())
	f.setArchived(res.Task.ThreadID, true)
	tickOK(t, e, nil)
	if ch := f.channel(res.Task.ThreadID); ch == nil || ch.Archived {
		t.Fatal("tick must reopen a user-archived thread")
	}
	// Reopening posts nothing — state display only.
	if n := len(f.messages(res.Task.ThreadID)); n != 1 {
		t.Fatalf("reopen must be quiet, got %d messages", n)
	}
}

func TestTickRecreatesDeletedThread(t *testing.T) {
	f := newFakeDiscord(t, "g1")
	f.addChannel("chan1", ChannelKindForum)
	e := testEnv(t, f, "chan1", ChannelKindForum)
	res := createOK(t, e, baseCreate())
	f.deleteChannel(res.Task.ThreadID)

	tickOK(t, e, nil)
	task := loadTask(t, e.Home, res.Task.ID)
	if task.ThreadID == "" || task.ThreadID == res.Task.ThreadID {
		t.Fatalf("tick must recreate the deleted thread: %+v", task)
	}
	if owed := unregistered(t, e); len(owed) != 1 || owed[0].ThreadID != task.ThreadID {
		t.Fatalf("recreation must queue the new thread: %+v", owed)
	}
	if f.channel(task.ThreadID) == nil {
		t.Fatal("new thread must exist on the fake")
	}
}

func TestFinishOwnedJobRemoval(t *testing.T) {
	f := newFakeDiscord(t, "g1")
	f.addChannel("chan1", ChannelKindForum)
	e := testEnv(t, f, "chan1", ChannelKindForum)
	in := baseCreate()
	in.Wake = Wake{Kind: WakeJob}
	res := createOK(t, e, in)
	if _, err := LinkJob(e, res.Task.ID, "job-owned"); err != nil {
		t.Fatal(err)
	}
	closed, err := Finish(e, res.Task.ID, "build green")
	if err != nil {
		t.Fatal(err)
	}
	if closed.RemoveJobID != "job-owned" {
		t.Fatalf("owned job must be reported for removal, got %q", closed.RemoveJobID)
	}
	if closed.Task.State != StateDone || closed.Task.Result != "build green" {
		t.Fatalf("close must record the result: %+v", closed.Task)
	}
	if ch := f.channel(res.Task.ThreadID); ch == nil || !ch.Archived {
		t.Fatal("finish must archive the thread")
	}
	// Idempotent: finishing again posts nothing new.
	before := len(f.messages(res.Task.ThreadID))
	again, err := Finish(e, res.Task.ID, "build green")
	if err != nil || !again.AlreadyDone {
		t.Fatalf("second finish must be a no-op: %v %+v", err, again)
	}
	if len(f.messages(res.Task.ThreadID)) != before {
		t.Fatal("second finish must not re-post")
	}
}

func TestFinishPreExistingJobKept(t *testing.T) {
	f := newFakeDiscord(t, "g1")
	f.addChannel("chan1", ChannelKindForum)
	e := testEnv(t, f, "chan1", ChannelKindForum)
	in := baseCreate()
	in.Wake = Wake{Kind: WakeExistingJob, JobID: "job-theirs"}
	res := createOK(t, e, in)
	closed, err := Finish(e, res.Task.ThreadID, "answer arrived") // by thread ref
	if err != nil {
		t.Fatal(err)
	}
	if closed.RemoveJobID != "" {
		t.Fatal("a pre-existing job is never removed")
	}
}

func TestDropQuiet(t *testing.T) {
	f := newFakeDiscord(t, "g1")
	f.addChannel("chan1", ChannelKindForum)
	e := testEnv(t, f, "chan1", ChannelKindForum)
	res := createOK(t, e, baseCreate())
	closed, err := Drop(e, res.Task.ID, "not needed anymore")
	if err != nil {
		t.Fatal(err)
	}
	if closed.Task.State != StateDropped {
		t.Fatalf("state: %s", closed.Task.State)
	}
	msgs := f.messages(res.Task.ThreadID)
	if len(msgs) != 2 || strings.Contains(msgs[1].Content, "<@") {
		t.Fatalf("drop posts one quiet note: %+v", msgs)
	}
}

func TestUpdateDueAtRearmsReminder(t *testing.T) {
	f := newFakeDiscord(t, "g1")
	f.addChannel("chan1", ChannelKindForum)
	e := testEnv(t, f, "chan1", ChannelKindForum)
	in := baseCreate()
	in.Wake.DueAt = past(1)
	res := createOK(t, e, in)
	tickOK(t, e, nil) // posts the reminder

	newDue := future(2)
	if _, err := Update(e, res.Task.ID, UpdateInput{DueAt: &newDue}); err != nil {
		t.Fatal(err)
	}
	task := loadTask(t, e.Home, res.Task.ID)
	if !strings.HasPrefix(task.Wake.DueAt, "2026-12-24T14:00") {
		t.Fatalf("due_at must move: %q", task.Wake.DueAt)
	}
	// Not due yet at the new time.
	tickOK(t, e, nil)
	if n := len(f.messages(res.Task.ThreadID)); n != 2 {
		t.Fatalf("moved reminder must not fire early, got %d messages", n)
	}
	// Move time forward past the new due: fires once more.
	e.Now = e.Now.Add(3 * time.Hour)
	tickOK(t, e, nil)
	if n := len(f.messages(res.Task.ThreadID)); n != 3 {
		t.Fatalf("moved reminder must fire at the new time, got %d messages", n)
	}
}

func TestListOpenVsClosed(t *testing.T) {
	f := newFakeDiscord(t, "g1")
	f.addChannel("chan1", ChannelKindForum)
	e := testEnv(t, f, "chan1", ChannelKindForum)
	a := createOK(t, e, baseCreate())
	createOK(t, e, baseCreate())
	if _, err := Finish(e, a.Task.ID, "done"); err != nil {
		t.Fatal(err)
	}
	open, err := List(e, false)
	if err != nil || len(open) != 1 {
		t.Fatalf("open list: %v %+v", err, open)
	}
	all, err := List(e, true)
	if err != nil || len(all) != 2 {
		t.Fatalf("full list: %v", err)
	}
}

func TestFailedWakePostsRetryNextTick(t *testing.T) {
	for _, wake := range []Wake{{Kind: WakeCheckBy, CheckBy: past(1)}, {Kind: WakeExistingJob, JobID: "job"}} {
		t.Run(wake.Kind, func(t *testing.T) {
			f := newFakeDiscord(t, "g1")
			f.addChannel("c", ChannelKindForum)
			e := testEnv(t, f, "c", ChannelKindForum)
			in := baseCreate()
			in.Wake = wake
			in.Type = TypeWaiting
			a := createOK(t, e, in).Task
			jobs := map[string]JobFacts{"job": {Exists: false}}
			f.FailPosts = 1
			if r, err := Tick(e, jobs); err != nil || len(r.Errors) != 1 {
				t.Fatalf("expected a failed wake: %v %v", r, err)
			}
			tickOK(t, e, jobs)
			tickOK(t, e, jobs)
			if len(f.messages(a.ThreadID)) != 2 {
				t.Fatal("expected one wake after retry")
			}
		})
	}
}
func TestJobLinkWindow(t *testing.T) {
	for _, tc := range []struct {
		name   string
		linked bool
		age    time.Duration
		facts  map[string]JobFacts
		want   string
	}{
		{"awaiting link", false, time.Minute, nil, ""},
		{"abandoned", false, time.Hour, nil, "job_unlinked"},
		{"linked after list", true, time.Hour, map[string]JobFacts{}, ""},
		{"confirmed missing", true, time.Hour, map[string]JobFacts{"j": {Exists: false}}, FaultJobMissing},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := newFakeDiscord(t, "g1")
			f.addChannel("c", ChannelKindForum)
			e := testEnv(t, f, "c", ChannelKindForum)
			in := baseCreate()
			in.Wake = Wake{Kind: WakeJob}
			a := createOK(t, e, in).Task
			if tc.linked {
				if _, err := LinkJob(e, a.ID, "j"); err != nil {
					t.Fatal(err)
				}
			}
			e.Now = e.Now.Add(tc.age)
			tickOK(t, e, tc.facts)
			tickOK(t, e, tc.facts)
			got := loadTask(t, e.Home, a.ID)
			n := len(f.messages(a.ThreadID))
			if got.FaultKey != tc.want || (tc.want == "" && (got.State != StateOpen || n != 1)) || (tc.want != "" && (got.State != StateBroken || n != 2)) {
				t.Fatalf("fault %q state %s messages %d", got.FaultKey, got.State, n)
			}
		})
	}
}

func TestSameTitleSeparateThreads(t *testing.T) {
	for _, kind := range []int{ChannelKindForum, ChannelKindText} {
		f := newFakeDiscord(t, "g1")
		f.addChannel("c", kind)
		e := testEnv(t, f, "c", kind)
		a := createOK(t, e, baseCreate()).Task
		b := createOK(t, e, baseCreate()).Task
		if a.ThreadID == b.ThreadID || len(f.messages(a.ThreadID)) != 1 {
			t.Errorf("kind %d: second task took over thread %s", kind, a.ThreadID)
		}
	}
}

func TestOverlappingDisplayClaim(t *testing.T) {
	f := newFakeDiscord(t, "g1")
	f.addChannel("c", ChannelKindForum)
	e := testEnv(t, f, "c", ChannelKindForum)
	a := Task{ID: "a", State: StateCreating, ChannelID: "c", ChannelKind: ChannelKindForum}
	a.AcquireClaim("create", e.Now)
	if err := WithStore(e.Home, func(s *Store) (bool, error) { s.Tasks = append(s.Tasks, a); return true, nil }); err != nil {
		t.Fatal(err)
	}
	for range 2 {
		if err := ensureDisplay(e, a.ID, "create"); err == nil {
			t.Fatal("contender stole display claim")
		}
	}
}
func TestReprovisionMovesOpenTasks(t *testing.T) {
	f := newFakeDiscord(t, "g1")
	f.addChannel("old", ChannelKindForum)
	e := testEnv(t, f, "old", ChannelKindForum)
	in := baseCreate()
	in.Wake.DueAt = past(1)
	a := createOK(t, e, in).Task
	f.deleteChannel("old")
	f.deleteChannel(a.ThreadID)
	f.addChannel("new", ChannelKindText)
	e.Channel = ChannelMeta{ID: "new", Kind: ChannelKindText}
	tickOK(t, e, nil)
	tickOK(t, e, nil)
	got := loadTask(t, e.Home, a.ID)
	if got.ChannelID != "new" || got.ChannelKind != ChannelKindText || len(unregistered(t, e)) != 1 || len(f.messages("new")) != 1 || len(f.messages(got.ThreadID)) != 2 {
		t.Fatalf("expected one replacement and one reminder: %+v", got)
	}
}
