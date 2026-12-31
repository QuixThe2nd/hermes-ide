package hometasks

import (
	"strings"
	"testing"
	"time"
)

func TestMovedCheckBy(t *testing.T) {
	f := newFakeDiscord(t, "g1")
	f.addChannel("c", ChannelKindForum)
	e := testEnv(t, f, "c", ChannelKindForum)
	in := baseCreate()
	in.Type = TypeWaiting
	in.Wake = Wake{Kind: WakeCheckBy, CheckBy: past(1)}
	a := createOK(t, e, in).Task
	tickOK(t, e, nil)

	next := future(1)
	moved, err := Update(e, a.ID, UpdateInput{CheckBy: &next})
	if err != nil {
		t.Fatal(err)
	}
	if tags := f.channel(a.ThreadID).AppliedTags; moved.State != StateOpen || len(tags) != 1 || tags[0] != "tag-wait" {
		t.Errorf("future checkpoint: state %s, tags %v", moved.State, tags)
	}
	tickOK(t, e, nil)
	if len(f.messages(a.ThreadID)) != 2 {
		t.Fatal("moved deadline fired early")
	}
	e.Now = e.Now.Add(time.Hour)
	tickOK(t, e, nil)
	tickOK(t, e, nil)
	msgs := f.messages(a.ThreadID)
	if len(msgs) != 3 || msgs[1].Nonce == msgs[2].Nonce || !strings.Contains(msgs[2].Content, zoned(next)) {
		t.Fatalf("expected one distinct ping per deadline, got %+v", msgs[1:])
	}
}

func TestUnchangedCheckBy(t *testing.T) {
	f := newFakeDiscord(t, "g1")
	f.addChannel("c", ChannelKindText)
	e := testEnv(t, f, "c", ChannelKindText)
	in := baseCreate()
	in.Type = TypeWaiting
	in.Wake = Wake{Kind: WakeCheckBy, CheckBy: "2026-12-24T12:00:00+01:00"}
	a := createOK(t, e, in).Task
	tickOK(t, e, nil)
	same, what := past(1), "Wait for review"
	for _, edit := range []UpdateInput{{What: &what}, {CheckBy: &same}} {
		updated, err := Update(e, a.ID, edit)
		if err != nil || !updated.CheckByPinged || updated.State != StateNeedsYou {
			t.Fatalf("edit rearmed the same checkpoint: %+v, %v", updated, err)
		}
		tickOK(t, e, nil)
	}
	if len(f.messages(a.ThreadID)) != 2 {
		t.Fatal("duplicate ping after edits")
	}
	later := future(1)
	if _, err := Update(e, a.ID, UpdateInput{CheckBy: &later}); err != nil {
		t.Fatal(err)
	}
	if starter := f.messages("c")[0].Content; !strings.Contains(starter, "waiting") || !strings.Contains(starter, zoned(later)) {
		t.Fatalf("stale starter: %s", starter)
	}
}

func TestCheckByMovedBackCrashRecovery(t *testing.T) {
	f := newFakeDiscord(t, "g1")
	f.addChannel("c", ChannelKindForum)
	e := testEnv(t, f, "c", ChannelKindForum)
	in := baseCreate()
	in.Wake = Wake{Kind: WakeCheckBy, CheckBy: past(1)}
	a := createOK(t, e, in).Task
	tickOK(t, e, nil)
	for _, at := range []string{future(1), past(1)} {
		if _, err := Update(e, a.ID, UpdateInput{CheckBy: &at}); err != nil {
			t.Fatal(err)
		}
	}
	f.EatPostResponse = true
	if result, err := Tick(e, nil); err != nil || len(result.Errors) != 1 || loadTask(t, e.Home, a.ID).CheckByPinged {
		t.Fatalf("new deadline incorrectly treated as delivered: %+v %v", result, err)
	}
	f.EatPostResponse = false
	f.FailPosts = 1 // history recovery must not even attempt a duplicate POST
	tickOK(t, e, nil)
	tickOK(t, e, nil)
	got := loadTask(t, e.Home, a.ID)
	if !got.CheckByPinged || got.State != StateNeedsYou || len(f.messages(a.ThreadID)) != 3 {
		t.Fatalf("lost or duplicated checkpoint: %+v", got)
	}
}

func TestMovedCheckByPreservesQuestion(t *testing.T) {
	f := newFakeDiscord(t, "g1")
	f.addChannel("c", ChannelKindForum)
	e := testEnv(t, f, "c", ChannelKindForum)
	in := baseCreate()
	in.Wake = Wake{Kind: WakeCheckBy, CheckBy: past(1)}
	a := createOK(t, e, in).Task
	tickOK(t, e, nil)
	if _, err := reportNeed(t, e, a.ID, "Which version?"); err != nil {
		t.Fatal(err)
	}
	later := future(1)
	got, err := Update(e, a.ID, UpdateInput{CheckBy: &later})
	if err != nil || got.State != StateNeedsYou || got.CheckByPinged {
		t.Fatalf("moving checkpoint cleared a separate question: %+v %v", got, err)
	}
	got, err = reportNeed(t, e, a.ID, "")
	if err != nil || got.State != StateOpen {
		t.Fatalf("clearing question should now reopen task: %+v %v", got, err)
	}
}
