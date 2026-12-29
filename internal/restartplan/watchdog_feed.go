package restartplan

import (
	"fmt"
	"time"
)

// systemd kills the gateway unit when WatchdogSec passes without an accepted
// WATCHDOG=1. Under NotifyAccess=main only the current main PID is heard, so an
// overlap restart changes whose pings count in the middle of the countdown.
//
// The 2026-12-25 incident (WatchdogSec=90s, a ping every 45s): the
// predecessor's last ping was 31s old when it handed MAINPID to its successor.
// The successor claimed authority 29s later, started its pings 5s after that,
// and scheduled the first one a whole cadence ahead. systemd killed the unit
// 90s after the predecessor's last ping, with a healthy gateway inside.
//
// The contract (shared with gateway/systemd_notify.py and
// gateway/overlap_restart.py):
//
//   - The datagram that moves MAINPID is itself a ping. The countdown restarts
//     at the handover, however old the predecessor's last ping was.
//   - An overlap successor starts pinging when it starts booting, because the
//     handover can land at any point of its boot. Every other gateway starts
//     once it is running. Pings never say the gateway is ready.
//   - The first ping is due at once, later ones every half interval. After a
//     handover the longest silence is therefore half an interval plus whatever
//     holds the event loop.
//   - A late ping means the loop was held. During boot that is ordinary work,
//     and the pings go on once the loop turns again. In a running gateway it
//     ends the pings for good, so systemd replaces the process. A loop that is
//     stuck for good sends nothing in either phase.
//   - A planned exit that cannot hand over yet waits on the event loop, which
//     stops the ping task of a process that is still the main PID. The wait
//     pings in its place. A hard-exit backstop that parks does not: it runs
//     because the stop never finished, and only the loop can show it is alive.

// HandoverDatagram is the notification that makes successorPID the main PID.
// systemd checks the sender once per datagram, so the ping in it is accepted
// from the predecessor even though the same datagram demotes it.
func HandoverDatagram(successorPID int, watchdogConfigured bool) string {
	datagram := fmt.Sprintf("MAINPID=%d", successorPID)
	if watchdogConfigured {
		datagram += "\nWATCHDOG=1"
	}
	return datagram
}

// FeedStart is the boot milestone at which a gateway starts its pings.
type FeedStart string

const (
	// FeedNever: the watchdog is off; send nothing.
	FeedNever FeedStart = "never"
	// FeedAtBoot: before the long boot work, without reporting readiness.
	FeedAtBoot FeedStart = "boot"
	// FeedWhenRunning: together with READY=1.
	FeedWhenRunning FeedStart = "running"
)

// ResolveFeedStart decides when a gateway starts its pings.
//
// launchedAsSuccessor is how the process was started, not whether it is still
// waiting for authority. The predecessor frees the lock when its drain starts,
// so a successor can own it before its boot work and still be handed MAINPID
// in the middle of that work.
func ResolveFeedStart(watchdogEnabled, launchedAsSuccessor bool) FeedStart {
	switch {
	case !watchdogEnabled:
		return FeedNever
	case launchedAsSuccessor:
		return FeedAtBoot
	default:
		return FeedWhenRunning
	}
}

// PingCadence is the time between two pings: half of WatchdogSec, as
// sd_watchdog_enabled(3) recommends.
func PingCadence(interval time.Duration) time.Duration {
	return max(10*time.Millisecond, interval/2)
}

// LagTolerance is how late a running gateway's ping may be. Cadence and
// tolerance together stay below WatchdogSec, so a gateway that is only slow
// decides its own case before systemd does.
func LagTolerance(interval time.Duration) time.Duration {
	return max(100*time.Millisecond, interval/4)
}

// PingOnTick decides whether a ping that is lag late is still sent. Answering
// false ends the pings for the life of the process.
//
// booting is the phase in which the wait for this ping began. A boot step that
// holds the loop can finish right before readiness, and judging its delay by
// the new phase would silence a gateway that has just become healthy.
func PingOnTick(interval, lag time.Duration, booting bool) bool {
	return booting || lag <= LagTolerance(interval)
}

// PlannedExitPass is one attempt of a draining predecessor to exit, after its
// stop has finished. It either exits or is repeated a moment later.
type PlannedExitPass struct {
	Identity     SuccessorIdentity
	SuccessorPID int
	// NewerGenerationPID is the newest live generation the registry mirror
	// names beside this process, 0 when there is none.
	NewerGenerationPID int
	SystemdManaged     bool
	TransferSucceeds   bool // systemd's socket took the MAINPID datagram
	WatchdogConfigured bool
}

// receiver is the live gateway that must become the unit's main PID before
// this process may exit, 0 when no transfer is due. Our own live successor
// comes first; once it is gone, the newest live generation takes its place.
func (p PlannedExitPass) receiver() int {
	switch {
	case !p.SystemdManaged:
		return 0
	case p.Identity == IdentityLive:
		return p.SuccessorPID
	case p.Identity == IdentityDead, p.Identity == IdentityNone:
		return p.NewerGenerationPID
	default:
		return 0
	}
}

// Action is what the attempt leads to, for a receiver that outlives its
// transfer: exit 76, exit 75, or another attempt (HardExitPark).
func (p PlannedExitPass) Action() HardExitAction {
	return ResolveHardExitAction(
		string(p.Identity), p.NewerGenerationPID != 0, p.SystemdManaged,
		p.receiver() != 0 && p.TransferSucceeds)
}

// Datagrams lists what the attempt sends to systemd. An attempt that exits
// sends no ping of its own: the handover datagram already carries one, and
// without a gateway to hand over to nothing is left to keep alive.
func (p PlannedExitPass) Datagrams() []string {
	sent := []string{}
	if pid := p.receiver(); pid != 0 {
		sent = append(sent, HandoverDatagram(pid, p.WatchdogConfigured))
	}
	if p.Action() == HardExitPark && p.WatchdogConfigured {
		sent = append(sent, "WATCHDOG=1")
	}
	return sent
}
