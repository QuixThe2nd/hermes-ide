package hometasks

import (
	"net/http"
	"testing"
	"time"
)

// Discord can take seconds to answer. Holding the store lock meanwhile stalls
// every other process, including the tool call the user is waiting on.
func TestNoStoreLockDuringDiscordCalls(t *testing.T) {
	for _, kind := range []int{ChannelKindForum, ChannelKindText} {
		f := newFakeDiscord(t, "g")
		f.addChannel("c", kind)
		e := testEnv(t, f, "c", kind)
		calls := 0
		f.Before = func(_ http.ResponseWriter, method, path string, _ []byte) bool {
			calls++
			free := make(chan struct{})
			go func() {
				_ = WithStore(e.Home, func(*Store) (bool, error) { return false, nil })
				close(free)
			}()
			select {
			case <-free:
			case <-time.After(2 * time.Second):
				t.Errorf("kind %d: store lock held during %s %s", kind, method, path)
			}
			return false
		}

		in := baseCreate()
		in.Wake = Wake{Kind: WakeCheckBy, CheckBy: past(1)}
		checkpoint := createOK(t, e, in).Task
		tickOK(t, e, nil)
		if got := loadTask(t, e.Home, checkpoint.ID); !got.CheckByPinged {
			t.Fatalf("checkpoint not reached: %+v", got)
		}
		title, need := "Renamed", "Which one?"
		if _, err := Update(e, checkpoint.ID, UpdateInput{Title: &title, NeedsYou: &need}); err != nil {
			t.Fatal(err)
		}

		in.Wake = Wake{Kind: WakeJob, Prompt: "check", Schedule: "every 1h"}
		watcher := createOK(t, e, in).Task
		if err := WatcherError(e, watcher.ID, "disk full"); err != nil {
			t.Fatal(err)
		}
		if _, err := LinkJob(e, watcher.ID, "j"); err != nil {
			t.Fatal(err)
		}
		if err := Activated(e, watcher.ID, "j", ""); err != nil {
			t.Fatal(err)
		}
		tickOK(t, e, map[string]JobFacts{"j": {Exists: true, Paused: true}})
		f.setArchived(watcher.ThreadID, true)
		f.deleteChannel(checkpoint.ThreadID)
		tickOK(t, e, map[string]JobFacts{"j": {Exists: true, Enabled: true}})
		if _, err := Finish(e, watcher.ID, "done"); err != nil {
			t.Fatal(err)
		}
		if _, err := Drop(e, checkpoint.ID, ""); err != nil {
			t.Fatal(err)
		}
		if calls == 0 {
			t.Fatal("no Discord calls observed")
		}
	}
}
