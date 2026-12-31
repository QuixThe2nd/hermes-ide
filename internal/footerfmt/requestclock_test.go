package footerfmt

import (
	"testing"
	"time"
)

func TestRequestClockCountsOnlyTheLatestSend(t *testing.T) {
	now := time.Unix(0, 0)
	clock := RequestClock{Now: func() time.Time { return now }}
	wait := func(seconds int) { now = now.Add(time.Duration(seconds) * time.Second) }

	if got := clock.Seconds(); got != 0 {
		t.Errorf("before any request: Seconds = %v, want 0", got)
	}
	resend := clock.Begin()
	wait(30) // a failed attempt and its backoff
	resend()
	wait(2)
	if got := clock.Seconds(); got != 2 {
		t.Errorf("after a retry: Seconds = %v, want 2", got)
	}
	if got := SpeedField(90, clock.Seconds()); got != "45t/s" {
		t.Errorf("speed after a retry = %q, want 45t/s", got)
	}

	next := clock.Begin()
	wait(3)
	resend() // the abandoned request is still retrying
	if got := clock.Seconds(); got != 3 {
		t.Errorf("after an abandoned request's resend: Seconds = %v, want 3", got)
	}
	next()
	wait(1)
	if got := clock.Seconds(); got != 1 {
		t.Errorf("after the current request's resend: Seconds = %v, want 1", got)
	}
}
