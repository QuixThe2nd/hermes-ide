package restartplan

import (
	"fmt"
	"slices"
	"sort"
	"strings"
	"testing"
	"time"
)

const (
	unitWatchdog   = 90 * time.Second
	predecessorPID = 100
	successorPID   = 200
	newerPID       = 300
)

// datagram is one sd_notify message on the unit's timeline.
type datagram struct {
	at     time.Duration
	sender int
	text   string
}

// killedAt plays systemd with NotifyAccess=main. The clock starts with the
// first accepted ping; it reports when the watchdog expires before the end.
func killedAt(sent []datagram, end time.Duration) (time.Duration, bool) {
	sort.SliceStable(sent, func(i, j int) bool { return sent[i].at < sent[j].at })
	mainPID, lastPing := predecessorPID, time.Duration(-1)
	expired := func(now time.Duration) bool { return lastPing >= 0 && now-lastPing > unitWatchdog }
	for _, message := range sent {
		if message.at > end || expired(message.at) {
			break
		}
		if message.sender != mainPID {
			continue // decided once per datagram, before its fields apply
		}
		for _, field := range strings.Split(message.text, "\n") {
			if field == "WATCHDOG=1" {
				lastPing = message.at
			}
			_, _ = fmt.Sscanf(field, "MAINPID=%d", &mainPID)
		}
	}
	return lastPing + unitWatchdog, expired(end)
}

// span is a stretch of time in which something holds the event loop.
type span struct{ from, to time.Duration }

// gatewayProcess is one gateway generation on the unit's timeline.
type gatewayProcess struct {
	pid                 int
	launchedAsSuccessor bool
	bootsAt, runsAt     time.Duration
	held                []span
}

// pings lists what the process sends until end, following the contract.
func (p gatewayProcess) pings(end time.Duration) []datagram {
	var due time.Duration
	switch ResolveFeedStart(true, p.launchedAsSuccessor) {
	case FeedAtBoot:
		due = p.bootsAt
	case FeedWhenRunning:
		due = p.runsAt
	}
	var sent []datagram
	booting := due < p.runsAt
	for {
		now := due
		for _, hold := range p.held {
			if now >= hold.from && now < hold.to {
				now = hold.to
			}
		}
		if now > end || !PingOnTick(unitWatchdog, now-due, booting) {
			return sent
		}
		sent = append(sent, datagram{now, p.pid, "WATCHDOG=1"})
		if booting {
			due = now
		}
		due += PingCadence(unitWatchdog)
		if due < now {
			due = now + PingCadence(unitWatchdog)
		}
		booting = now < p.runsAt
	}
}

// TestIncidentTimeline replays 2026-12-25 in seconds after 14:42:39, the
// predecessor's last accepted ping: handover at 31, successor claim at 60, its
// pings started at 65 with the first one due at 110.
func TestIncidentTimeline(t *testing.T) {
	const handover, running, end = 31 * time.Second, 65 * time.Second, 10 * time.Minute
	lastPing := datagram{0, predecessorPID, "WATCHDOG=1"}

	before := []datagram{lastPing, {handover, predecessorPID, HandoverDatagram(successorPID, false)}}
	for at := running + PingCadence(unitWatchdog); at <= end; at += PingCadence(unitWatchdog) {
		before = append(before, datagram{at, successorPID, "WATCHDOG=1"})
	}
	if at, killed := killedAt(before, end); !killed || at != unitWatchdog {
		t.Fatalf("the model misses the incident: killed=%t at %s, want the kill at 14:44:09", killed, at)
	}

	successor := gatewayProcess{pid: successorPID, launchedAsSuccessor: true, runsAt: running}
	after := append(successor.pings(end),
		lastPing, datagram{handover, predecessorPID, HandoverDatagram(successorPID, true)})
	if at, killed := killedAt(after, end); killed {
		t.Fatalf("systemd still kills the successor at %s", at)
	}
}

// TestNoHandoverPhaseKillsAHealthySuccessor covers every phase the two ping
// timers can be in at the handover, and every boot stage of the successor.
func TestNoHandoverPhaseKillsAHealthySuccessor(t *testing.T) {
	const handover = 40 * time.Minute
	const end = handover + 10*time.Minute
	stages := map[string]time.Duration{
		"already running": -time.Minute, "claims at once": 0, "claims late": 29 * time.Second,
		"slow boot": 5 * time.Minute, "never claims": 24 * time.Hour,
	}
	for stage, runsAfter := range stages {
		for age := time.Duration(0); age < unitWatchdog; age += time.Second {
			for booted := time.Duration(0); booted <= PingCadence(unitWatchdog); booted += time.Second {
				successor := gatewayProcess{
					pid: successorPID, launchedAsSuccessor: true,
					bootsAt: handover - booted, runsAt: handover + runsAfter,
				}
				sent := append(successor.pings(end),
					datagram{handover - age, predecessorPID, "WATCHDOG=1"},
					datagram{handover, predecessorPID, HandoverDatagram(successorPID, true)})
				if at, killed := killedAt(sent, end); killed {
					t.Fatalf("%s: killed %s after the handover (last ping %s old, successor up for %s)",
						stage, at-handover, age, booted)
				}
			}
		}
	}
}

// TestHeldLoop: the same stall is forgiven while booting, also when it ends
// after the gateway came up, and is fatal in a running gateway.
func TestHeldLoop(t *testing.T) {
	const runsAt, end = 2 * time.Minute, 20 * time.Minute
	rows := []struct {
		name  string
		hold  span
		fatal bool
	}{
		{"boot step", span{10 * time.Second, 80 * time.Second}, false},
		{"boot step that ends after readiness", span{100 * time.Second, 170 * time.Second}, false},
		{"running gateway, within tolerance", span{305 * time.Second, 335 * time.Second}, false},
		{"running gateway", span{305 * time.Second, 385 * time.Second}, true},
		{"stuck for good while booting", span{10 * time.Second, 24 * time.Hour}, true},
		{"stuck for good while running", span{305 * time.Second, 24 * time.Hour}, true},
	}
	for _, row := range rows {
		t.Run(row.name, func(t *testing.T) {
			gateway := gatewayProcess{
				pid: predecessorPID, launchedAsSuccessor: true, runsAt: runsAt, held: []span{row.hold},
			}
			if at, killed := killedAt(gateway.pings(end), end); killed != row.fatal {
				t.Fatalf("killed=%t (at %s), want %t", killed, at, row.fatal)
			}
		})
	}
}

// TestLateGatewayJudgesItselfFirst: a tick at the edge of the tolerance must
// still reach systemd in time, for every interval a unit can be given.
func TestLateGatewayJudgesItselfFirst(t *testing.T) {
	for interval := time.Second; interval <= 24*time.Hour; interval += 7 * time.Second {
		if slowest := PingCadence(interval) + LagTolerance(interval); slowest >= interval {
			t.Fatalf("WatchdogSec=%s: a tolerated ping can be %s apart", interval, slowest)
		}
	}
}

// TestParkedPredecessorKeepsTheUnit: the successor cannot be identified for ten
// minutes after the predecessor's stop. The wait must carry the unit, and its
// end must leave the successor a fresh countdown.
func TestParkedPredecessorKeepsTheUnit(t *testing.T) {
	const parked, identified, end = 40 * time.Second, 10 * time.Minute, 20 * time.Minute
	const retry = 200 * time.Millisecond
	for _, waitPings := range []bool{false, true} {
		successor := gatewayProcess{pid: successorPID, launchedAsSuccessor: true, runsAt: time.Minute}
		sent := append(successor.pings(end), datagram{0, predecessorPID, "WATCHDOG=1"})
		pass := PlannedExitPass{
			Identity: IdentityUnknown, SuccessorPID: successorPID,
			SystemdManaged: true, TransferSucceeds: true, WatchdogConfigured: true,
		}
		for at := parked; at <= identified; at += retry {
			if at == identified {
				pass.Identity = IdentityLive
			}
			for _, text := range pass.Datagrams() {
				if waitPings || pass.Identity == IdentityLive {
					sent = append(sent, datagram{at, predecessorPID, text})
				}
			}
		}
		if at, killed := killedAt(sent, end); killed == waitPings {
			t.Errorf("wait pings=%t: killed=%t (at %s)", waitPings, killed, at)
		}
	}
}

// mainPIDAfter plays the same systemd for another question: which process is
// the unit's main PID once everything was sent.
func mainPIDAfter(sent []datagram) int {
	mainPID := predecessorPID
	for _, message := range sent {
		if message.sender == mainPID {
			_, _ = fmt.Sscanf(message.text, "MAINPID=%d", &mainPID)
		}
	}
	return mainPID
}

// TestLostSuccessorLeavesTheUnitToItsHeir: the predecessor's successor started
// a newer generation and left. The predecessor finishes draining as main PID
// and repeats its exit attempt until it may go. Whatever happens meanwhile, it
// leaves behind a live main PID whenever a gateway lives, and the unit is fed
// throughout.
func TestLostSuccessorLeavesTheUnitToItsHeir(t *testing.T) {
	const drained, end = 40 * time.Second, 20 * time.Minute
	const retry = 200 * time.Millisecond
	const later, latest = 5 * time.Minute, 10 * time.Minute
	const nextPID = 400
	type heirFrom struct {
		at  time.Duration
		pid int
	}
	rows := []struct {
		name     string
		mirror   []heirFrom    // the newest live generation, as it changes
		accepted time.Duration // systemd takes no transfer before this
		exit     HardExitAction
		exitsAt  time.Duration
		mainPID  int
	}{
		{"hands over at once", []heirFrom{{0, newerPID}}, 0, HardExitOverlap, drained, newerPID},
		{"waits for the transfer", []heirFrom{{0, newerPID}}, latest, HardExitOverlap, latest, newerPID},
		{"the heir hands on meanwhile", []heirFrom{{0, newerPID}, {later, nextPID}}, latest,
			HardExitOverlap, latest, nextPID},
		{"the heir dies meanwhile", []heirFrom{{0, newerPID}, {later, 0}}, latest,
			HardExitRequested, later, predecessorPID},
		{"no heir", nil, 0, HardExitRequested, drained, predecessorPID},
	}
	for _, identity := range []SuccessorIdentity{IdentityDead, IdentityNone} {
		for _, row := range rows {
			t.Run(string(identity)+"/"+row.name, func(t *testing.T) {
				pass := PlannedExitPass{Identity: identity, SystemdManaged: true, WatchdogConfigured: true}
				sent := []datagram{{0, predecessorPID, "WATCHDOG=1"}}
				at := drained
				for ; at < end; at += retry {
					for _, heir := range row.mirror {
						if at >= heir.at {
							pass.NewerGenerationPID = heir.pid
						}
					}
					pass.TransferSucceeds = at >= row.accepted
					for _, text := range pass.Datagrams() {
						if pass.TransferSucceeds || text == "WATCHDOG=1" {
							sent = append(sent, datagram{at, predecessorPID, text})
						}
					}
					if pass.Action() != HardExitPark {
						break
					}
				}
				if exit := pass.Action(); exit != row.exit || at != row.exitsAt {
					t.Fatalf("leaves with %q after %s, want %q after %s", exit, at, row.exit, row.exitsAt)
				}
				if mainPID := mainPIDAfter(sent); mainPID != row.mainPID {
					t.Fatalf("the unit's main PID is %d after the exit, want %d", mainPID, row.mainPID)
				}
				watched := at
				if row.exit == HardExitOverlap {
					watched = end
					heir := gatewayProcess{pid: row.mainPID, launchedAsSuccessor: true, runsAt: time.Minute}
					sent = append(sent, heir.pings(end)...)
				}
				if killed, expired := killedAt(sent, watched); expired {
					t.Fatalf("the watchdog kills the unit at %s", killed)
				}
			})
		}
	}
}

// TestEveryPlannedExitAttemptMatchesTheBackstop walks every attempt. Both ways
// out must reach the same decision, and an attempt may only name the gateway
// that decision protects.
func TestEveryPlannedExitAttemptMatchesTheBackstop(t *testing.T) {
	booleans := []bool{false, true}
	for _, identity := range []SuccessorIdentity{IdentityLive, IdentityDead, IdentityUnknown, IdentityNone} {
		for _, newer := range []int{0, newerPID} {
			for _, managed := range booleans {
				for _, taken := range booleans {
					pass := PlannedExitPass{
						Identity: identity, SuccessorPID: successorPID, NewerGenerationPID: newer,
						SystemdManaged: managed, TransferSucceeds: taken, WatchdogConfigured: true,
					}
					backstop := ResolveRunnerHardExit(
						identity != IdentityNone, string(identity), newer != 0, managed, taken)
					if got := pass.Action(); got != backstop {
						t.Errorf("%+v answers %q, but the backstop %q", pass, got, backstop)
					}
					carrier := map[SuccessorIdentity]int{
						IdentityLive: successorPID, IdentityDead: newer, IdentityNone: newer,
					}[identity]
					var want []string
					if managed && carrier != 0 {
						want = append(want, HandoverDatagram(carrier, true))
					}
					if backstop == HardExitPark {
						want = append(want, "WATCHDOG=1")
					}
					if got := pass.Datagrams(); !slices.Equal(got, want) {
						t.Errorf("%+v sends %q, want %q", pass, got, want)
					}
				}
			}
		}
	}
}

// watchdogCase carries the shared-table fields of the watchdog ops.
type watchdogCase struct {
	SuccessorPID        int              `json:"successor_pid"`
	NewerGenerationPID  int              `json:"newer_generation_pid"`
	WatchdogEnabled     bool             `json:"watchdog_enabled"`
	LaunchedAsSuccessor bool             `json:"launched_as_successor"`
	IntervalSeconds     float64          `json:"interval_seconds"`
	LagSeconds          float64          `json:"lag_seconds"`
	Booting             bool             `json:"booting"`
	ExpectDatagram      string           `json:"expect_datagram"`
	ExpectStart         FeedStart        `json:"expect_start"`
	ExpectTick          *tickExpectation `json:"expect_tick"`
	// planned_exit_pass inputs reuse the hard_exit_runner fields.
	ExpectDatagrams []string `json:"expect_datagrams"`
}

// tickExpectation is the watchdog_tick wire answer.
type tickExpectation struct {
	CadenceSeconds float64 `json:"cadence_seconds"`
	Ping           bool    `json:"ping"`
}

func checkWatchdogCase(t *testing.T, tc sharedCase) {
	t.Helper()
	switch tc.Op {
	case "mainpid_datagram":
		if got := HandoverDatagram(tc.SuccessorPID, tc.WatchdogEnabled); got != tc.ExpectDatagram {
			t.Fatalf("HandoverDatagram(%d, %t) = %q, want %q",
				tc.SuccessorPID, tc.WatchdogEnabled, got, tc.ExpectDatagram)
		}
	case "feed_start":
		if got := ResolveFeedStart(tc.WatchdogEnabled, tc.LaunchedAsSuccessor); got != tc.ExpectStart {
			t.Fatalf("ResolveFeedStart(%t, %t) = %q, want %q",
				tc.WatchdogEnabled, tc.LaunchedAsSuccessor, got, tc.ExpectStart)
		}
	case "watchdog_tick":
		if tc.ExpectTick == nil {
			t.Fatalf("watchdog_tick case %q has no expectation", tc.Name)
		}
		interval := time.Duration(tc.IntervalSeconds * float64(time.Second))
		lag := time.Duration(tc.LagSeconds * float64(time.Second))
		got := tickExpectation{PingCadence(interval).Seconds(), PingOnTick(interval, lag, tc.Booting)}
		if got != *tc.ExpectTick {
			t.Fatalf("a tick %s late on WatchdogSec=%s (booting=%t) = %+v, want %+v",
				lag, interval, tc.Booting, got, *tc.ExpectTick)
		}
	}
}

func checkPlannedExitCase(t *testing.T, tc sharedCase) {
	t.Helper()
	pass := PlannedExitPass{
		Identity: SuccessorIdentity(tc.SuccessorIdentity), SuccessorPID: tc.SuccessorPID,
		NewerGenerationPID: tc.NewerGenerationPID, SystemdManaged: tc.SystemdManaged,
		TransferSucceeds: tc.MainpidTransferSucceeds, WatchdogConfigured: tc.WatchdogEnabled,
	}
	if tc.ExpectDatagrams == nil {
		t.Fatalf("planned_exit_pass case %q has no expectation", tc.Name)
	}
	if got := pass.Datagrams(); !slices.Equal(got, tc.ExpectDatagrams) {
		t.Fatalf("%+v sends %q, want %q", pass, got, tc.ExpectDatagrams)
	}
}

// TestSharedTableCoversEveryFeedAnswer keeps the Python parity rows honest: a
// start milestone or a tick verdict without a row would lose its pin.
func TestSharedTableCoversEveryFeedAnswer(t *testing.T) {
	starts := map[FeedStart]bool{FeedNever: false, FeedAtBoot: false, FeedWhenRunning: false}
	lateVerdicts := map[bool]bool{}
	for _, tc := range loadSharedCases(t) {
		if tc.Op == "feed_start" {
			starts[tc.ExpectStart] = true
		}
		if tc.Op == "watchdog_tick" && tc.LagSeconds > 0 {
			lateVerdicts[tc.ExpectTick.Ping] = true
		}
	}
	for start, covered := range starts {
		if !covered {
			t.Errorf("no feed_start row answers %q", start)
		}
	}
	if len(lateVerdicts) != 2 {
		t.Errorf("late ticks are only covered with these verdicts: %v", lateVerdicts)
	}
}
