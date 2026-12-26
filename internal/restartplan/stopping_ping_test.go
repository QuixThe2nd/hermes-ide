package restartplan

import (
	"testing"
	"time"
)

// watchdogKills plays systemd for one stop: it reports whether the unit's
// watchdog expires before the stop completes. The last ping before the stop
// may be a whole cadence old.
func watchdogKills(told, pinging bool, watchdog, stopFor time.Duration) bool {
	if told {
		return false // the unit left the running state; WatchdogSec no longer applies
	}
	cadence := watchdog / 2
	lastPing := -cadence
	for now := time.Duration(0); now < stopFor; now += time.Second {
		if pinging && now-lastPing >= cadence {
			lastPing = now
		}
		if now-lastPing > watchdog {
			return true
		}
	}
	return false
}

// TestNoStopIsKilledByItsOwnWatchdog runs every hard-exit action through stops
// of every practical length: either systemd knows about the stop, or it keeps
// getting pings until the stop is over.
func TestNoStopIsKilledByItsOwnWatchdog(t *testing.T) {
	watchdog := 90 * time.Second
	stops := []time.Duration{time.Second, watchdog, 5 * time.Minute, 24 * time.Hour}
	for _, action := range []HardExitAction{HardExitRequested, HardExitOverlap, HardExitPark} {
		told, pinging := NotifyStoppingOnAction(action), KeepPingingOnAction(action)
		if told && pinging {
			t.Errorf("%s: pings continue after STOPPING=1", action)
		}
		for _, stopFor := range stops {
			if watchdogKills(told, pinging, watchdog, stopFor) {
				t.Errorf("%s: systemd kills a %s stop (told=%t, pinging=%t)", action, stopFor, told, pinging)
			}
		}
	}
	// The incident itself, so a model that never kills cannot pass above.
	if !watchdogKills(false, false, watchdog, 5*time.Minute) {
		t.Error("the model misses the incident: silent, untold, and still waiting for a job")
	}
}

// TestKeepPingingIgnoresTheHandoverState: the ping decision is made at the head
// of the stop, before the MAINPID transfer. If the transfer could change the
// answer, the pings would end while this process is still the main PID.
func TestKeepPingingIgnoresTheHandoverState(t *testing.T) {
	for _, row := range hardExitSpace {
		atHead := KeepPingingOnAction(ResolveHardExitAction(row.identity, row.newerLive, false, false))
		got := KeepPingingOnAction(ResolveHardExitAction(row.identity, row.newerLive, row.managed, row.handoverDone))
		if got != atHead {
			t.Errorf("%s newer=%t: keep pinging = %t with managed=%t handover=%t, but %t at the head",
				row.identity, row.newerLive, got, row.managed, row.handoverDone, atHead)
		}
	}
}

func checkStoppingPingCase(t *testing.T, tc sharedCase) {
	t.Helper()
	if tc.ExpectKeepPinging == nil {
		t.Fatalf("stopping_ping case %q has no expectation", tc.Name)
	}
	action := ResolveHardExitAction(
		tc.SuccessorIdentity, tc.NewerLiveGeneration, tc.SystemdManaged, tc.MainpidHandoverDone)
	if got := KeepPingingOnAction(action); got != *tc.ExpectKeepPinging {
		t.Fatalf("KeepPingingOnAction(%s) = %t, want %t", action, got, *tc.ExpectKeepPinging)
	}
}

// TestSharedTableCoversBothPingAnswers keeps the Python parity rows honest.
func TestSharedTableCoversBothPingAnswers(t *testing.T) {
	covered := map[bool]bool{}
	for _, tc := range loadSharedCases(t) {
		if tc.ExpectKeepPinging != nil {
			covered[*tc.ExpectKeepPinging] = true
		}
	}
	if len(covered) != 2 {
		t.Errorf("the shared table covers only these ping answers: %v", covered)
	}
}
