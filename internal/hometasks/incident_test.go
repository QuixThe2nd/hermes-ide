package hometasks

import (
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
