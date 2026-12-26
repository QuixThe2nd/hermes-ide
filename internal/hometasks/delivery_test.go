package hometasks

import "testing"

func TestRecoverPostedWakeWithLiveClaim(t *testing.T) {
	for _, tc := range []struct {
		wake Wake
		key  string
		want string
	}{
		{Wake{Kind: WakeCheckBy, CheckBy: past(1)}, "checkby", StateNeedsYou},
		{Wake{Kind: WakeDue, DueAt: past(1)}, "reminder:" + past(1), StateOpen},
		{Wake{Kind: WakeExistingJob, JobID: "job"}, "fault:" + FaultJobMissing, StateBroken},
	} {
		t.Run(tc.wake.Kind, func(t *testing.T) {
			f := newFakeDiscord(t, "g1")
			f.addChannel("c", ChannelKindForum)
			e := testEnv(t, f, "c", ChannelKindForum)
			in := baseCreate()
			in.Wake = tc.wake
			a := createOK(t, e, in).Task
			nonce, _ := a.AcquireClaim(tc.key, e.Now)
			if err := SaveStore(e.Home, &Store{Version: 1, Tasks: []Task{a}}); err != nil {
				t.Fatal(err)
			}
			if _, err := e.discord().PostMessage(a.ThreadID, "already posted", nonce); err != nil {
				t.Fatal(err)
			}
			jobs := map[string]JobFacts{"job": {Exists: false}}
			tickOK(t, e, jobs)
			tickOK(t, e, jobs)
			got := loadTask(t, e.Home, a.ID)
			if got.State != tc.want || len(got.Claims) != 0 || len(f.messages(a.ThreadID)) != 2 {
				t.Fatalf("live claim did not recover exactly once: %+v", got)
			}
		})
	}
}
