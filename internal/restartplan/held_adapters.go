package restartplan

// An overlap successor holds back the platform adapters it cannot share with
// its predecessor (WhatsApp, Telegram, a webhook port, ...) and connects them
// after it has claimed authority and every older generation has exited. That
// moment is unbounded: the predecessor may be finishing an hour-long turn. By
// then the successor is an ordinary serving gateway, and it may itself have
// been asked to restart.
//
// The 2026-12-24 incident: gateway B was serving with WhatsApp held back until
// A exited, and was draining for its own restart around a running scheduled
// job. A exited, B's watcher connected the held adapter through the startup
// path, and that path read "restart requested" as "abort startup". It called
// stop() under the job, about 3.5 seconds after A's exit, and systemd killed
// the unit 76 seconds later.
//
// The contract (shared with gateway/overlap_restart.py):
//
//   - Connecting held adapters never stops the gateway. No answer below means
//     "stop": the restart's own wait for active work is the only thing that
//     may end a gateway that has finished starting.
//   - A draining gateway connects nothing new. It is about to hand its
//     platforms to a successor, and a fresh connection would fight that
//     successor for the credential.
//   - A connect that was in flight when the drain began is torn down, even if
//     it succeeded in the meantime. Its adapter was never registered, so
//     stop() would not find it and its poller would outlive the gateway's
//     interest in it.
//   - A drain can be rolled back, and then the gateway keeps serving. So a
//     drain only postpones: whatever it kept from connecting stays held and
//     connects after the rollback. Only a shutdown, which cannot be rolled
//     back, releases held adapters for good.
//   - Owning the gateway lock is no proof that a predecessor is gone. It
//     frees the lock when its drain starts and keeps its platform locks until
//     it exits, so a successor holds these adapters through its whole boot.
//   - A lock conflict met after a handover ends by itself, when the older
//     gateway exits, so it is retried.
//
// Startup itself is outside the drain rules: a restart requested while
// start() is still running aborts the startup and stops, because nothing is
// being served yet.

// HeldAdapterAction is what the gateway may do with its held-back adapters
// right now.
type HeldAdapterAction string

const (
	// HeldAdapterConnect: the gateway is serving; connect them.
	HeldAdapterConnect HeldAdapterAction = "connect"
	// HeldAdapterHold: a drain is in progress; keep them for a rollback.
	HeldAdapterHold HeldAdapterAction = "hold"
	// HeldAdapterDrop: the gateway is stopping; nothing will connect them.
	HeldAdapterDrop HeldAdapterAction = "drop"
)

// HoldAdapterAtStart decides whether an adapter waits for the handover
// instead of connecting now. hubCapable adapters share one connection between
// generations and never wait.
//
// claimPending means an older generation still owns the gateway lock. A
// successor that already owns it may still have a draining predecessor, so
// launchedAsSuccessor holds the adapter as well. That ends when the gateway
// is running: from then on the generation array answers, and holding on would
// keep the adapter back for good.
func HoldAdapterAtStart(hubCapable, claimPending, launchedAsSuccessor, running bool) bool {
	return !hubCapable && (claimPending || launchedAsSuccessor && !running)
}

// RetryFailedConnect decides whether an adapter whose first connect reported
// an error is queued for reconnect or parked until someone acts.
//
// adapterRetryable is the adapter's own verdict and is never overruled. It
// calls a lock conflict retryable because the holder may exit. At a cold
// start that holder is another gateway configured with the same credential,
// and retrying would leave this one alive and deaf, so the conflict is
// parked. After a handover it is most likely an older generation that has
// not finished exiting.
func RetryFailedConnect(adapterRetryable, lockConflict, afterHandover bool) bool {
	return adapterRetryable && (afterHandover || !lockConflict)
}

// ResolveHeldAdapterAction decides whether held-back adapters may connect.
//
// request_restart raises restartRequested and draining together, and a
// rollback clears both. Either one alone still holds the adapters, which is
// how the startup abort check reads the same pair: with only half the evidence
// of a drain, waiting costs a poll and connecting may cost the credential.
//
// shuttingDown means stop() has begun or finished. It wins over a drain
// because stop() raises the drain flag itself and nothing rolls stop() back;
// answering "hold" there would build a replacement adapter that no one will
// ever connect.
func ResolveHeldAdapterAction(restartRequested, draining, shuttingDown bool) HeldAdapterAction {
	switch {
	case shuttingDown:
		return HeldAdapterDrop
	case restartRequested || draining:
		return HeldAdapterHold
	default:
		return HeldAdapterConnect
	}
}

// HeldConnectState is how far one held adapter's connect got before the
// gateway looked at it again.
type HeldConnectState string

const (
	// HeldConnectNotStarted: connect() was never called, so the adapter owns
	// no socket, lock or subprocess.
	HeldConnectNotStarted HeldConnectState = "not_started"
	// HeldConnectFinished: connect() ran to its own end, whether it
	// succeeded, failed or raised.
	HeldConnectFinished HeldConnectState = "finished"
	// HeldConnectInterrupted: a drain or shutdown cancelled connect().
	HeldConnectInterrupted HeldConnectState = "interrupted"
)

// HeldAdapterSettlement is what happens to one held adapter once its connect
// is no longer running.
type HeldAdapterSettlement struct {
	// Publish hands the outcome to the ordinary connect bookkeeping, which
	// registers a success and queues a failure for reconnect.
	Publish bool `json:"publish"`
	// TearDown disconnects the adapter and clears its "connecting" status.
	TearDown bool `json:"tear_down"`
	// HoldAgain keeps the platform held so a later pass connects it.
	HoldAgain bool `json:"hold_again"`
}

// SettleHeldAdapter decides what becomes of a held adapter, given the action
// in force after its connect settled.
//
//   - Only a connect that finished while the gateway may still connect is
//     published. One that finished during a drain is not, however it ended: a
//     success would serve from a draining gateway, and a failure would enter
//     the reconnect queue, which does not know about the drain.
//   - An interrupted connect is never published, even when the drain was
//     rolled back before anyone looked. There is no result to publish, and
//     treating the gap as a failure would report an outage that did not
//     happen.
//   - Everything that started and is not published is torn down. An adapter
//     that never started has nothing to tear down, and disconnecting it would
//     burn a usable instance.
//   - Everything not published stays held, unless the gateway is stopping.
//
// An unrecognized state is handled like an interrupted connect: tearing down
// an idle adapter is harmless, leaving a live one unregistered is not.
func SettleHeldAdapter(action HeldAdapterAction, state HeldConnectState) HeldAdapterSettlement {
	publish := action == HeldAdapterConnect && state == HeldConnectFinished
	return HeldAdapterSettlement{
		Publish:   publish,
		TearDown:  !publish && state != HeldConnectNotStarted,
		HoldAgain: !publish && action != HeldAdapterDrop,
	}
}
