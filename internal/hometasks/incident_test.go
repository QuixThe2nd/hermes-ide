package hometasks

import (
	"strings"
	"testing"
	"time"
)

func TestSchedulerRetryLag(t *testing.T) {
	j := healthyJob()
	j.SchedulerRetry, j.LastStatus = true, "error"
	j.NextRunAt = testNow.Add(-20 * time.Second).Format(time.RFC3339)
	if key, cause := JobFault(j, testNow); key != "" {
		t.Errorf("normal lag: %s", cause)
	}
	if key, _ := JobFault(j, testNow.Add(time.Hour)); key == "" {
		t.Error("wedged retry hidden")
	}
}

func TestContinuousFailure(t *testing.T) {
	f := newFakeDiscord(t, "g")
	f.addChannel("c", ChannelKindForum)
	e := testEnv(t, f, "c", ChannelKindForum)
	in := baseCreate()
	in.Wake = Wake{Kind: WakeExistingJob, JobID: "j"}
	a := createOK(t, e, in).Task
	tick := func(status string) {
		j := healthyJob()
		j.LatestExecutionStatus = status
		if status != "completed" {
			j.LastStatus = "error"
		}
		tickOK(t, e, map[string]JobFacts{"j": j})
	}
	for _, status := range []string{"failed", "claimed", "running", "failed"} {
		tick(status)
	}
	if n := len(f.messages(a.ThreadID)); n != 2 {
		t.Fatalf("one failure incident produced %d pings", n-1)
	}
	tick("completed")
	if loadTask(t, e.Home, a.ID).State != StateOpen {
		t.Fatal("success did not clear incident")
	}
	tick("failed")
	if len(f.messages(a.ThreadID)) != 3 {
		t.Fatal("new failure not reported")
	}
}

func TestLostFaultThenRecovery(t *testing.T) {
	f := newFakeDiscord(t, "g")
	f.addChannel("c", ChannelKindForum)
	e := testEnv(t, f, "c", ChannelKindForum)
	in := baseCreate()
	in.Wake = Wake{Kind: WakeExistingJob, JobID: "j"}
	a := createOK(t, e, in).Task
	bad := map[string]JobFacts{"j": {Exists: true, Enabled: false}}
	f.EatPostResponse = true
	if result, err := Tick(e, bad); err != nil || len(result.Errors) == 0 || len(f.messages(a.ThreadID)) != 2 {
		t.Fatalf("expected delivered ping with lost response: %+v, %v", result, err)
	}
	f.EatPostResponse = false
	restartSender(t, f, e, loadTask(t, e.Home, a.ID))
	tickOK(t, e, map[string]JobFacts{"j": healthyJob()})
	tickOK(t, e, bad)
	tickOK(t, e, bad)
	if n := len(f.messages(a.ThreadID)) - 1; n != 2 {
		t.Fatalf("two incidents produced %d pings", n)
	}
}

func TestAlternatingCauses(t *testing.T) {
	for _, kind := range []int{ChannelKindForum, ChannelKindText} {
		f := newFakeDiscord(t, "g")
		f.addChannel("c", kind)
		e := testEnv(t, f, "c", kind)
		in := baseCreate()
		in.Wake = Wake{Kind: WakeExistingJob, JobID: "j"}
		a := createOK(t, e, in).Task
		failed := healthyJob()
		failed.LastStatus, failed.LastError = "error", "original failure"
		tick := func(j JobFacts) { tickOK(t, e, map[string]JobFacts{"j": j}) }
		tick(failed)
		tick(JobFacts{Unavailable: true})
		restartSender(t, f, e, loadTask(t, e.Home, a.ID))
		tick(JobFacts{Exists: true, Enabled: true, LatestExecutionStatus: "running"})
		tick(failed)
		tick(JobFacts{Exists: true, Paused: true})
		failed.LastError = "current failure"
		tick(failed)
		if n := len(f.messages(a.ThreadID)) - 1; n != 3 {
			t.Errorf("three causes in one incident produced %d pings", n)
		}
		display := a.ThreadID
		if kind == ChannelKindText {
			display = a.ChannelID
		}
		if !strings.Contains(f.messages(display)[0].Content, failed.LastError) {
			t.Error("display did not return to current failure")
		}
	}
}
