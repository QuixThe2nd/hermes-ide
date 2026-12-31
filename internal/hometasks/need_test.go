package hometasks

import (
	"reflect"
	"strings"
	"testing"
)

func reportNeed(t *testing.T, e *Env, ref, message string) (*Task, error) {
	t.Helper()
	return Update(e, ref, UpdateInput{NeedsYou: &message})
}

func TestNeedRetry(t *testing.T) {
	for _, mode := range []string{"refused", "lost response"} {
		t.Run(mode, func(t *testing.T) {
			f := newFakeDiscord(t, "g1")
			f.addChannel("c", ChannelKindText)
			e := testEnv(t, f, "c", ChannelKindText)
			in := baseCreate()
			in.Wake = Wake{Kind: WakeDue, DueAt: past(1)}
			a := createOK(t, e, in).Task
			if mode == "refused" {
				f.FailPosts = 1
			} else {
				f.EatPostResponse = true
			}
			const question = "Which branch?"
			if _, err := reportNeed(t, e, a.ThreadID, question); err == nil {
				t.Fatal("failed post reported as delivered")
			}
			if got := loadTask(t, e.Home, a.ID); got.NeedPinged || got.NeedsYou != question {
				t.Fatalf("failed delivery must stay pending: %+v", got)
			}
			f.EatPostResponse = false
			tickOK(t, e, nil)
			if !loadTask(t, e.Home, a.ID).NeedPinged {
				t.Fatal("tick did not recover pending need")
			}
			updated, err := reportNeed(t, e, a.ID, question)
			if err != nil || updated.State != StateNeedsYou || updated.LastPostedFor != in.Wake.DueAt {
				t.Fatalf("need or independent reminder lost: %+v %v", updated, err)
			}
			var pings int
			for _, msg := range f.messages(a.ThreadID) {
				if strings.Contains(msg.Content, question) && strings.Contains(msg.Content, "<@owner-1>") {
					pings++
				}
			}
			if pings != 1 || !strings.Contains(f.messages("c")[0].Content, "needs you") {
				t.Fatalf("expected one owner ping and updated starter, got %d pings", pings)
			}
		})
	}
}

func TestNeedAndFaultAreIndependent(t *testing.T) {
	f := newFakeDiscord(t, "g1")
	f.addChannel("c", ChannelKindForum)
	e := testEnv(t, f, "c", ChannelKindForum)
	in := baseCreate()
	in.Wake = Wake{Kind: WakeExistingJob, JobID: "job"}
	a := createOK(t, e, in).Task
	broken := map[string]JobFacts{"job": {Exists: false}}
	healthy := map[string]JobFacts{"job": healthyJob()}
	check := func(state, tag string) {
		t.Helper()
		got := loadTask(t, e.Home, a.ID)
		tags := f.channel(a.ThreadID).AppliedTags
		if got.State != state || len(tags) != 1 || tags[0] != tag || !reflect.DeepEqual(got.Wake, a.Wake) {
			t.Fatalf("want %s, got %s with tags %v, wake %+v", state, got.State, tags, got.Wake)
		}
	}
	report := func(message string) {
		t.Helper()
		if _, err := reportNeed(t, e, a.ID, message); err != nil {
			t.Fatal(err)
		}
	}
	report("Which build?")
	tickOK(t, e, broken)
	check(StateBroken, "tag-broken")
	tickOK(t, e, healthy)
	check(StateNeedsYou, "tag-needs")
	report("Which build?")
	if len(f.messages(a.ThreadID)) != 3 {
		t.Fatal("recovery must not repeat the question")
	}
	tickOK(t, e, broken)
	report("Which region?")
	check(StateBroken, "tag-broken")
	report("")
	check(StateBroken, "tag-broken")
	tickOK(t, e, healthy)
	check(StateOpen, "tag-rem")
}

func TestInvalidNeed(t *testing.T) {
	f := newFakeDiscord(t, "g1")
	f.addChannel("c", ChannelKindForum)
	e := testEnv(t, f, "c", ChannelKindForum)
	a := createOK(t, e, baseCreate()).Task
	if _, err := reportNeed(t, e, a.ID, " \n"); err == nil {
		t.Fatal("blank question must not be a silent clear")
	}
	if _, err := Drop(e, a.ID, "cancel"); err != nil {
		t.Fatal(err)
	}
	if _, err := reportNeed(t, e, a.ID, "Which build?"); err == nil || len(f.messages(a.ThreadID)) != 2 {
		t.Fatal("a closed task must not ask for input")
	}
}

func TestNeedDuringThreadRepair(t *testing.T) {
	f := newFakeDiscord(t, "g1")
	f.addChannel("c", ChannelKindForum)
	e := testEnv(t, f, "c", ChannelKindForum)
	a := createOK(t, e, baseCreate()).Task
	f.deleteChannel(a.ThreadID)
	if _, err := reportNeed(t, e, a.ID, "Which build?"); err == nil {
		t.Fatal("missing thread must not count as delivery")
	}
	tickOK(t, e, nil)
	got := loadTask(t, e.Home, a.ID)
	msgs := f.messages(got.ThreadID)
	if got.ThreadID == a.ThreadID || !got.NeedPinged || len(msgs) != 2 || !strings.Contains(msgs[1].Content, "Which build?") {
		t.Fatalf("pending need missing from replacement thread: %+v", msgs)
	}
}

// A rebuilt thread is saved before its opening post is in it.
func TestNeedWaitsForOpeningPost(t *testing.T) {
	f := newFakeDiscord(t, "g1")
	f.addChannel("c", ChannelKindText)
	e := testEnv(t, f, "c", ChannelKindText)
	task := halfRebuilt(t, f, e, baseCreate())
	const question = "Which branch?"
	asked, err := reportNeed(t, e, task.ID, question)
	if err == nil || !strings.Contains(err.Error(), "request saved, waiting for thread") || asked == nil {
		t.Errorf("want a saved request that waits for the thread, got %+v, %v", asked, err)
	}
	if msgs := f.messages(task.ThreadID); len(msgs) != 0 {
		t.Errorf("asked before the opening post: %+v", msgs)
	}
	if saved := loadTask(t, e.Home, task.ID); saved.NeedsYou != question || saved.NeedPinged {
		t.Errorf("the request must stay pending: %+v", saved)
	}
	for range 2 {
		tickOK(t, e, nil)
		openingThenPing(t, f, e, task.ID, question)
	}
	if saved := loadTask(t, e.Home, task.ID); saved.ThreadID != task.ThreadID || !saved.NeedPinged {
		t.Errorf("the ping is not recorded in the same thread: %+v", saved)
	}
}
