package hometasks

import (
	"net/http"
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
type intercept func(*http.Request) (*http.Response, error)

func (fn intercept) RoundTrip(r *http.Request) (*http.Response, error) { return fn(r) }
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
