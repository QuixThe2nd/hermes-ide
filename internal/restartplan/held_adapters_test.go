package restartplan

import (
	"fmt"
	"strings"
	"testing"
)

// heldActionSpace is every input of ResolveHeldAdapterAction.
var heldActionSpace = []struct {
	restartRequested, draining, shuttingDown bool
	want                                     HeldAdapterAction
	why                                      string
}{
	{false, false, false, HeldAdapterConnect, "a serving gateway connects what it held back"},
	{true, true, false, HeldAdapterHold, "the incident: draining for a restart around a running job"},
	{true, false, false, HeldAdapterHold, "a committed restart holds even without the drain flag"},
	{false, true, false, HeldAdapterHold, "a drain holds even without a committed restart"},
	{true, true, true, HeldAdapterDrop, "the restart reached stop(), which cannot be rolled back"},
	{false, true, true, HeldAdapterDrop, "a plain stop raises the drain flag itself"},
	{true, false, true, HeldAdapterDrop, "stop() lowers the drain flag at its very end"},
	{false, false, true, HeldAdapterDrop, "a finished stop leaves nothing to connect for"},
}

func TestResolveHeldAdapterActionFullSpace(t *testing.T) {
	seen := map[[3]bool]bool{}
	for _, row := range heldActionSpace {
		seen[[3]bool{row.restartRequested, row.draining, row.shuttingDown}] = true
		got := ResolveHeldAdapterAction(row.restartRequested, row.draining, row.shuttingDown)
		if got != row.want {
			t.Errorf("ResolveHeldAdapterAction(restart=%t, draining=%t, stopping=%t) = %q, want %q (%s)",
				row.restartRequested, row.draining, row.shuttingDown, got, row.want, row.why)
		}
	}
	if len(seen) != 8 {
		t.Fatalf("the table covers %d of 8 input combinations", len(seen))
	}
}

// heldSettlementSpace is every action and connect state, plus a state no
// caller should send.
var heldSettlementSpace = []struct {
	action HeldAdapterAction
	state  HeldConnectState
	want   HeldAdapterSettlement
	why    string
}{
	{HeldAdapterConnect, HeldConnectFinished, HeldAdapterSettlement{Publish: true},
		"the ordinary path: register a success, queue a failure for reconnect"},
	{HeldAdapterConnect, HeldConnectInterrupted, HeldAdapterSettlement{TearDown: true, HoldAgain: true},
		"the drain was rolled back before the interrupted connect was settled"},
	{HeldAdapterConnect, HeldConnectNotStarted, HeldAdapterSettlement{HoldAgain: true},
		"the drain was rolled back after this adapter had been passed over"},
	{HeldAdapterHold, HeldConnectFinished, HeldAdapterSettlement{TearDown: true, HoldAgain: true},
		"the connect landed inside the drain; serving from it would be new work"},
	{HeldAdapterHold, HeldConnectInterrupted, HeldAdapterSettlement{TearDown: true, HoldAgain: true},
		"the drain cut the connect short; a rollback must still connect it"},
	{HeldAdapterHold, HeldConnectNotStarted, HeldAdapterSettlement{HoldAgain: true},
		"the incident: never connected, so nothing to tear down"},
	{HeldAdapterDrop, HeldConnectFinished, HeldAdapterSettlement{TearDown: true},
		"stop() does not know an unregistered adapter, so it must go here"},
	{HeldAdapterDrop, HeldConnectInterrupted, HeldAdapterSettlement{TearDown: true},
		"a cancelled connect may hold half its resources"},
	{HeldAdapterDrop, HeldConnectNotStarted, HeldAdapterSettlement{},
		"nothing was opened and nothing will be"},
	{HeldAdapterConnect, HeldConnectState("?"), HeldAdapterSettlement{TearDown: true, HoldAgain: true},
		"an unrecognized state may be live, so it is torn down"},
}

func TestSettleHeldAdapterFullSpace(t *testing.T) {
	for _, row := range heldSettlementSpace {
		if got := SettleHeldAdapter(row.action, row.state); got != row.want {
			t.Errorf("SettleHeldAdapter(%q, %q) = %+v, want %+v (%s)",
				row.action, row.state, got, row.want, row.why)
		}
	}
}

// heldEvent is one thing that can happen to a gateway holding an adapter.
// Several may happen between two polls, which is where the races live.
type heldEvent string

const (
	predecessorExits heldEvent = "predecessor-exits"
	drainBegins      heldEvent = "drain-begins"
	drainRolledBack  heldEvent = "drain-rolled-back"
	connectSucceeds  heldEvent = "connect-succeeds"
	connectFails     heldEvent = "connect-fails"
	stopBegins       heldEvent = "stop-begins"
	watcherPolls     heldEvent = "watcher-polls"
)

var heldEvents = []heldEvent{
	predecessorExits, drainBegins, drainRolledBack,
	connectSucceeds, connectFails, stopBegins, watcherPolls,
}

// heldGateway models one held adapter in a gateway that follows the two rules.
// It is a value type, so a walk can branch by copying it.
type heldGateway struct {
	predecessorGone, draining, stopping bool

	held       bool // waiting for its first (or next) connect
	connecting bool // connect() is running
	landed     bool // connect() returned, but nobody has looked yet
	live       bool // the platform connection is open
	registered bool // the runner serves from it, so stop() will find it
	retrying   bool // in the reconnect queue
}

func (g *heldGateway) action() HeldAdapterAction {
	return ResolveHeldAdapterAction(g.draining, g.draining, g.stopping)
}

func (g *heldGateway) settle(state HeldConnectState) {
	settlement := SettleHeldAdapter(g.action(), state)
	succeeded := g.live
	g.connecting, g.landed, g.held = false, false, settlement.HoldAgain
	if settlement.TearDown {
		g.live = false
	}
	if settlement.Publish {
		g.registered, g.retrying = succeeded, !succeeded
	}
}

func (g *heldGateway) apply(event heldEvent) {
	switch event {
	case predecessorExits:
		g.predecessorGone = true
	case drainBegins:
		g.draining = true
	case drainRolledBack:
		g.draining = g.draining && g.stopping // stop() is never rolled back
	case connectSucceeds, connectFails:
		if g.connecting && !g.landed {
			g.landed, g.live = true, event == connectSucceeds
		}
	case stopBegins:
		g.draining, g.stopping = true, true
	case watcherPolls:
		g.poll()
	}
}

// poll is what the Python watcher does each time it wakes.
func (g *heldGateway) poll() {
	switch {
	case g.landed:
		g.settle(HeldConnectFinished)
	case g.connecting && g.action() != HeldAdapterConnect:
		g.settle(HeldConnectInterrupted)
	case g.held && g.action() == HeldAdapterDrop:
		g.settle(HeldConnectNotStarted)
	case g.held && g.predecessorGone && g.action() == HeldAdapterConnect:
		g.held, g.connecting = false, true
	}
}

// violation names the first broken promise after one event, or "".
func (g heldGateway) violation(before heldGateway, event heldEvent) string {
	mayConnect := before.predecessorGone && !before.draining && !before.stopping
	switch {
	case g.connecting && !before.connecting && !mayConnect:
		return "a connect began while draining, stopping, or beside a live predecessor"
	case (g.registered && !before.registered || g.retrying && !before.retrying) && !mayConnect:
		return "an adapter was published into a draining gateway"
	case event != watcherPolls:
		return ""
	case g.live && !g.registered:
		return "a live connection is not registered, so stop() cannot find it"
	case g.connecting && g.action() != HeldAdapterConnect:
		return "a connect is still running after the watcher saw the drain"
	case g.stopping && g.held:
		return "a stopping gateway still holds the adapter"
	case !g.stopping && !g.held && !g.connecting && !g.registered && !g.retrying:
		return "the adapter was lost"
	}
	return ""
}

// TestHeldAdapterEveryEventOrder walks every order of events up to a fixed
// length, checks the promises after each one, and checks that every gateway
// that was not stopped still ends up with its adapter once the drain is rolled
// back and the predecessor is gone.
func TestHeldAdapterEveryEventOrder(t *testing.T) {
	const depth = 7
	recovery := []heldEvent{
		drainRolledBack, predecessorExits, watcherPolls, watcherPolls, connectSucceeds, watcherPolls,
	}
	var history []heldEvent
	fail := func(problem string) {
		steps := make([]string, len(history))
		for i, event := range history {
			steps[i] = string(event)
		}
		t.Fatalf("%s after %s", problem, strings.Join(steps, ", "))
	}
	var walk func(g heldGateway)
	walk = func(g heldGateway) {
		if !g.stopping {
			recovered := g
			for _, event := range recovery {
				recovered.apply(event)
			}
			if !recovered.retrying && !(recovered.registered && recovered.live) {
				fail(fmt.Sprintf("a rolled-back drain never connected the adapter (%+v)", recovered))
			}
		}
		if len(history) == depth {
			return
		}
		for _, event := range heldEvents {
			next := g
			next.apply(event)
			history = append(history, event)
			if problem := next.violation(g, event); problem != "" {
				fail(problem)
			}
			walk(next)
			history = history[:len(history)-1]
		}
	}
	walk(heldGateway{held: true})
}

func checkHeldAdapterCase(t *testing.T, tc sharedCase) {
	t.Helper()
	if tc.ExpectHeld == nil {
		t.Fatalf("held_adapter case %q has no expectation", tc.Name)
	}
	action := ResolveHeldAdapterAction(tc.RestartRequested, tc.Draining, tc.ShuttingDown)
	got := heldExpectation{action, SettleHeldAdapter(action, HeldConnectState(tc.ConnectState))}
	if got != *tc.ExpectHeld {
		t.Fatalf("held adapter (restart=%t, draining=%t, stopping=%t, connect %s) = %+v, want %+v",
			tc.RestartRequested, tc.Draining, tc.ShuttingDown, tc.ConnectState, got, *tc.ExpectHeld)
	}
}

// TestSharedTableCoversEveryHeldAdapterAnswer keeps the Python parity rows
// honest: every action and every connect state needs a row.
func TestSharedTableCoversEveryHeldAdapterAnswer(t *testing.T) {
	missing := map[string]bool{
		"connect": true, "hold": true, "drop": true,
		"not_started": true, "finished": true, "interrupted": true,
	}
	for _, tc := range loadSharedCases(t) {
		if tc.ExpectHeld != nil {
			delete(missing, string(tc.ExpectHeld.Action))
			delete(missing, tc.ConnectState)
		}
	}
	for answer := range missing {
		t.Errorf("no shared row covers %s", answer)
	}
}

// firstConnectCase carries the shared-table fields of the adapter_start and
// failed_connect ops. launched_as_successor is watchdogCase's.
type firstConnectCase struct {
	HubCapable       bool  `json:"hub_capable"`
	ClaimPending     bool  `json:"claim_pending"`
	Running          bool  `json:"running"`
	ExpectHold       *bool `json:"expect_hold"`
	AdapterRetryable bool  `json:"adapter_retryable"`
	LockConflict     bool  `json:"lock_conflict"`
	AfterHandover    bool  `json:"after_handover"`
	ExpectRetry      *bool `json:"expect_retry"`
}

func checkFirstConnectCase(t *testing.T, tc sharedCase) {
	t.Helper()
	want := tc.ExpectHold
	got := HoldAdapterAtStart(tc.HubCapable, tc.ClaimPending, tc.LaunchedAsSuccessor, tc.Running)
	if tc.Op == "failed_connect" {
		want = tc.ExpectRetry
		got = RetryFailedConnect(tc.AdapterRetryable, tc.LockConflict, tc.AfterHandover)
	}
	if want == nil {
		t.Fatalf("%s case %q has no expectation", tc.Op, tc.Name)
	}
	if got != *want {
		t.Fatalf("%s case %q = %t, want %t", tc.Op, tc.Name, got, *want)
	}
}

// eachBool calls visit with every combination of n inputs.
func eachBool(n int, visit func(in []bool)) {
	for bits := range 1 << n {
		in := make([]bool, n)
		for i := range in {
			in[i] = bits>>i&1 == 1
		}
		visit(in)
	}
}

// TestHoldAtStartOnlyDuringAHandover walks every input. Waiting is right only
// while an older generation may hold the credential: holding a cold start
// back would leave its platforms down with nobody to wait for.
func TestHoldAtStartOnlyDuringAHandover(t *testing.T) {
	eachBool(4, func(in []bool) {
		hub, pending, successor, running := in[0], in[1], in[2], in[3]
		held := HoldAdapterAtStart(hub, pending, successor, running)
		switch {
		case hub && held:
			t.Errorf("a hub adapter waits: %v", in)
		case !pending && !successor && held:
			t.Errorf("a cold start waits: %v", in)
		case !pending && running && held:
			t.Errorf("a running gateway with authority waits again: %v", in)
		case !hub && !running && (pending || successor) && !held:
			t.Errorf("a booting successor connects beside its predecessor: %v", in)
		}
	})
}

// TestRetryFailedConnectRespectsTheAdapter walks every input. The adapter's
// refusal is final, a handover never makes a failure harder to retry, and
// only a lock conflict is judged by the handover at all.
func TestRetryFailedConnectRespectsTheAdapter(t *testing.T) {
	eachBool(2, func(in []bool) {
		retryable, conflict := in[0], in[1]
		cold := RetryFailedConnect(retryable, conflict, false)
		handover := RetryFailedConnect(retryable, conflict, true)
		if handover != retryable {
			t.Errorf("after a handover the adapter's verdict is %t, answer %t", retryable, handover)
		}
		if want := retryable && !conflict; cold != want {
			t.Errorf("cold start, retryable=%t conflict=%t: %t", retryable, conflict, cold)
		}
	})
}

// TestSuccessorGetsItsAdapterInEveryHandover plays one successor and one
// predecessor through every moment at which the predecessor can free the
// gateway lock and exit. The predecessor holds the platform lock until it
// exits. Whatever the order, the successor must not touch the platform before
// that during its boot, and it must own the platform in the end.
func TestSuccessorGetsItsAdapterInEveryHandover(t *testing.T) {
	const ticks = 12
	for runsAt := 1; runsAt < 5; runsAt++ {
		for freesAt := range ticks {
			for exitsAt := freesAt; exitsAt < ticks; exitsAt++ {
				connected, parked := false, false
				for now := range ticks + 1 {
					running := now >= runsAt
					if connected || parked || HoldAdapterAtStart(false, now < freesAt, true, running) {
						continue
					}
					if !running {
						t.Fatalf("connects while booting (frees %d, exits %d)", freesAt, exitsAt)
					}
					connected = now >= exitsAt
					parked = !connected && !RetryFailedConnect(true, true, true)
				}
				if !connected {
					t.Fatalf("no adapter (runs %d, frees %d, exits %d, parked=%t)",
						runsAt, freesAt, exitsAt, parked)
				}
			}
		}
	}
}
