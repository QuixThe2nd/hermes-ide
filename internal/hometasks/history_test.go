package hometasks

import (
	"strings"
	"testing"
	"time"
)

// Lose the sender's local state and Discord's short-lived POST dedupe cache.
func restartSender(t *testing.T, f *fakeDiscord, e *Env, task Task) {
	t.Helper()
	if err := SaveStore(e.Home, &Store{Version: 1, Tasks: []Task{task}}); err != nil {
		t.Fatal(err)
	}
	e.Now = e.Now.Add(time.Hour)
	e.client = nil
	f.mu.Lock()
	defer f.mu.Unlock()
	for _, ch := range f.channels {
		for i := range ch.Messages {
			ch.Messages[i].Nonce = ""
		}
	}
}

func TestHistoryAfterDedupeExpires(t *testing.T) {
	for _, action := range []string{"reminder", "fault", "checkby", "need", "finish", "starter", "first"} {
		t.Run(action, func(t *testing.T) {
			f := newFakeDiscord(t, "g")
			f.addChannel("c", ChannelKindText)
			e := testEnv(t, f, "c", ChannelKindText)
			in := baseCreate()
			in.What = strings.Repeat("long display ", 200)
			jobs := map[string]JobFacts{"j": {Exists: false}}
			switch action {
			case "reminder":
				in.Wake.DueAt = past(1)
			case "fault":
				in.Wake = Wake{Kind: WakeExistingJob, JobID: "j"}
			case "checkby":
				in.Wake = Wake{Kind: WakeCheckBy, CheckBy: past(1)}
			}
			a := createOK(t, e, in).Task
			before := a
			send := func() {
				if action == "finish" {
					if _, err := Finish(e, a.ID, "green"); err != nil {
						t.Fatal(err)
					}
				} else {
					tickOK(t, e, jobs)
				}
			}
			switch action {
			case "starter", "first":
				before.State, before.FirstMessageID = StateCreating, ""
				if action == "starter" {
					before.ThreadID, before.StarterMessageID = "", ""
				}
				before.AcquireClaim("create", e.Now)
			case "need":
				if err := before.setNeed("which build?"); err != nil {
					t.Fatal(err)
				}
				if _, err := reportNeed(t, e, a.ID, before.NeedsYou); err != nil {
					t.Fatal(err)
				}
			default:
				send()
			}
			messages := f.messages(a.ThreadID)
			if action != "starter" && action != "first" && len(messages) != 2 {
				t.Fatal("initial delivery missing")
			}
			restartSender(t, f, e, before)
			send()
			got := loadTask(t, e.Home, a.ID)
			if got.ThreadID != a.ThreadID || got.FirstMessageID != a.FirstMessageID || len(f.messages("c")) != 1 || len(f.messages(a.ThreadID)) != len(messages) {
				t.Fatalf("duplicate after restart: thread=%s first=%s posts=%d", got.ThreadID, got.FirstMessageID, len(f.messages(a.ThreadID)))
			}
		})
	}
}

func TestCopiedDeliveryIsNotOurs(t *testing.T) {
	f := newFakeDiscord(t, "g")
	f.addChannel("c", ChannelKindText)
	c := NewClient("tok", f.baseURL())
	id, err := c.PostMessage("c", "hello", "example")
	if err != nil {
		t.Fatal(err)
	}
	if got, found, err := c.MessageWithNonce("c", "example"); err != nil || !found || got != id {
		t.Fatal("could not recover bot message")
	}
	f.mu.Lock()
	f.channels["c"].Messages[0].Author = "someone-else"
	f.mu.Unlock()
	if _, found, err := c.MessageWithNonce("c", "example"); err != nil || found {
		t.Fatal("accepted another author's copy")
	}
}
