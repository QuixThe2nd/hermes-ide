package hometasks

import (
	"strings"
	"testing"
)

func TestCompletedOrGone(t *testing.T) {
	oneShot := JobFacts{Exists: true, State: "completed", Kind: "once", Enabled: false}
	if key, cause := JobFault(oneShot, testNow); key != FaultJobCompleted || !strings.Contains(cause, "still open") {
		t.Errorf("completed one-shot: %s: %s", key, cause)
	}
	oneShot.LastStatus, oneShot.LastError = "error", "build failed"
	if key, cause := JobFault(oneShot, testNow); key != FaultJobFailing || !strings.Contains(cause, oneShot.LastError) {
		t.Errorf("failed one-shot: %s: %s", key, cause)
	}
	gone := JobFacts{LatestExecutionStatus: "completed"}
	if _, cause := JobFault(gone, testNow); !strings.Contains(cause, "gone") || !strings.Contains(cause, "last run") {
		t.Errorf("only the last run is known to have succeeded: %s", cause)
	}
}
