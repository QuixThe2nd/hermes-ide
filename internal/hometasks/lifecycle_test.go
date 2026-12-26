package hometasks

import (
	"net/http"
	"strings"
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

func TestFinishDeletedThread(t *testing.T) {
	for _, kind := range []int{ChannelKindForum, ChannelKindText} {
		f := newFakeDiscord(t, "g")
		f.addChannel("c", kind)
		e := testEnv(t, f, "c", kind)
		a := createOK(t, e, baseCreate()).Task
		f.deleteChannel(a.ThreadID)
		closed, err := Finish(e, a.ThreadID, "build green")
		if err != nil {
			t.Fatal(err)
		}
		thread := closed.Task.ThreadID
		msgs := f.messages(thread)
		if len(msgs) != 2 || !strings.Contains(msgs[1].Content, "build green") || !strings.Contains(msgs[1].Content, OwnerPing(e.OwnerID)) || !f.channel(thread).Archived {
			t.Errorf("kind %d: missing result, ping or archive: %v", kind, msgs)
		}
	}
}

type intercept func(*http.Request) (*http.Response, error)

func (fn intercept) RoundTrip(r *http.Request) (*http.Response, error) { return fn(r) }

func TestCloseOverlap(t *testing.T) {
	for _, action := range []string{"tick", "drop"} {
		t.Run(action, func(t *testing.T) {
			f := newFakeDiscord(t, "g")
			f.addChannel("c", ChannelKindForum)
			e := testEnv(t, f, "c", ChannelKindForum)
			a := createOK(t, e, baseCreate()).Task
			other := *e
			other.client = nil
			e.discord().HTTP.Transport = intercept(func(r *http.Request) (*http.Response, error) {
				resp, err := http.DefaultTransport.RoundTrip(r)
				if r.Method == "PATCH" && f.channel(a.ThreadID).Archived {
					if action == "tick" {
						tickOK(t, &other, nil)
					} else {
						_, _ = Drop(&other, a.ID, "cancel")
					}
				}
				return resp, err
			})
			if _, err := Finish(e, a.ID, "green"); err != nil {
				t.Fatal(err)
			}
			if !f.channel(a.ThreadID).Archived || len(f.messages(a.ThreadID)) != 2 || loadTask(t, e.Home, a.ID).State != StateDone {
				t.Fatal("archive lost or competing close posted")
			}
		})
	}
}

func TestTickDuringCreate(t *testing.T) {
	f := newFakeDiscord(t, "g")
	f.addChannel("c", ChannelKindForum)
	e := testEnv(t, f, "c", ChannelKindForum)
	other := *e
	e.discord().HTTP.Transport = intercept(func(r *http.Request) (*http.Response, error) {
		if r.Method == "POST" {
			tickOK(t, &other, nil)
		}
		return http.DefaultTransport.RoundTrip(r)
	})
	createOK(t, e, baseCreate())
}

func TestLostFinishBlocksDrop(t *testing.T) {
	f := newFakeDiscord(t, "g")
	f.addChannel("c", ChannelKindForum)
	e := testEnv(t, f, "c", ChannelKindForum)
	a := createOK(t, e, baseCreate()).Task
	f.EatPostResponse = true
	if _, err := Finish(e, a.ID, "green"); err == nil {
		t.Fatal("expected post error")
	}
	f.EatPostResponse = false
	_, _ = Drop(e, a.ID, "cancel")
	tickOK(t, e, nil)
	got := loadTask(t, e.Home, a.ID)
	if got.State != StateDone || got.Result != "green" || len(f.messages(a.ThreadID)) != 2 || !f.channel(a.ThreadID).Archived {
		t.Fatal("lost original finish")
	}
}
