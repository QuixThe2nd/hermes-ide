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
