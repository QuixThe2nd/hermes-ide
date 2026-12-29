package restartplan

import (
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"sync"
	"testing"
	"time"
)

// sharedCase is one record of testdata/restart_cases.json — the same table
// the Python contract test (tests/gateway/test_restart_plan_contract.py)
// runs against gateway.restart.restart_transport_plan and the built
// cmd/restartplan binary.
type sharedCase struct {
	Name string `json:"name"`
	Op   string `json:"op"`
	// decide inputs
	Trigger    string `json:"trigger"`
	Supervised bool   `json:"supervised"`
	Container  bool   `json:"container"`
	ExpectPlan *Plan  `json:"expect"`
	// exit_code inputs (Supervised is shared; Trigger/Container unused)
	RestartRequested    bool `json:"restart_requested"`
	ViaService          bool `json:"via_service"`
	SuccessorStarted    bool `json:"successor_started"`
	NewerLiveGeneration bool `json:"newer_live_generation"`
	ExpectExitCode      *int `json:"expect_exit_code"`
	// probe_failed rows: the newer-generation probe raised instead of
	// answering; expect_probe_error marks a row whose decision is an error.
	ProbeFailed      bool `json:"probe_failed"`
	ExpectProbeError bool `json:"expect_probe_error"`
	// hard_exit inputs (the watchdog-exit decision): the successor's
	// /proc identity, whether the registry mirror shows a newer live
	// generation, and the systemd MAINPID handover state.
	SuccessorIdentity   string `json:"successor_identity"`
	SystemdManaged      bool   `json:"systemd_managed"`
	MainpidHandoverDone bool   `json:"mainpid_handover_done"`
	ExpectAction        string `json:"expect_action"`
	// hard_exit_runner inputs (the resolver's evidence selection):
	// SuccessorStarted/NewerLiveGeneration/SystemdManaged are shared; the
	// transfer is the resolver-layer input whose combined outcome feeds
	// the hard_exit rows' mainpid_handover_done.
	MainpidTransferSucceeds bool `json:"mainpid_transfer_succeeds"`
	// hard_exit_code inputs: the resolved action plus the code the backstop
	// was armed with, and the expected exit (expect_exited=false is PARK).
	Action        string `json:"action"`
	ArmedExitCode int    `json:"armed_exit_code"`
	ExpectCode    *int   `json:"expect_code"`
	ExpectExited  bool   `json:"expect_exited"`
	// stopping_notify inputs reuse the hard_exit fields; expect_notify is
	// whether the draining predecessor may emit sd_notify STOPPING=1 for
	// that action (nil = the row forgot its expectation).
	ExpectNotify *bool `json:"expect_notify"`
	// delegation_block inputs: one async-delegation record's status and
	// whether it is externally driven (no runner in this process).
	Status       string `json:"status"`
	External     bool   `json:"external"`
	ExpectBlocks *bool  `json:"expect_blocks"`
	// completion_hold inputs: a delivery hold's age and its bound;
	// expect_live is whether it still pins a restart.
	AgeSeconds float64 `json:"age_seconds"`
	MaxSeconds float64 `json:"max_seconds"`
	ExpectLive *bool   `json:"expect_live"`
	// accepted_result inputs: what became of an accepted result's turn, and
	// whether the end of the event's processing is what reports it.
	Turn             TurnOutcome     `json:"turn"`
	EventEnded       bool            `json:"event_ended"`
	ExpectSettlement DeliveryOutcome `json:"expect_settlement"`
	// held_adapter inputs (RestartRequested is shared) and the full answer.
	Draining     bool             `json:"draining"`
	ShuttingDown bool             `json:"shutting_down"`
	ConnectState string           `json:"connect_state"`
	ExpectHeld   *heldExpectation `json:"expect_held"`
	// stopping_ping inputs reuse the hard_exit fields.
	ExpectKeepPinging *bool `json:"expect_keep_pinging"`
	watchdogCase
	takeBackCase
	holdTraceCase
}

// heldExpectation is the held_adapter wire answer.
type heldExpectation struct {
	Action HeldAdapterAction `json:"action"`
	HeldAdapterSettlement
}

func loadSharedCases(t *testing.T) []sharedCase {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join("testdata", "restart_cases.json"))
	if err != nil {
		t.Fatalf("read shared table: %v", err)
	}
	var table struct {
		Cases []json.RawMessage `json:"cases"`
	}
	if err := json.Unmarshal(raw, &table); err != nil {
		t.Fatalf("parse shared table: %v", err)
	}
	if len(table.Cases) == 0 {
		t.Fatal("shared table has no cases")
	}
	var cases []sharedCase
	for _, encoded := range table.Cases {
		var tc sharedCase
		if err := json.Unmarshal(encoded, &tc); err != nil {
			t.Fatalf("parse case %s: %v", encoded, err)
		}
		cases = append(cases, tc)
	}
	return cases
}

// TestSharedTable pins every op's decision against the shared table: each row
// names its op and carries the inputs and the answer both twins must give.
// TestSharedTableNamesEveryOp guards the set of ops.
func TestSharedTable(t *testing.T) {
	for _, tc := range loadSharedCases(t) {
		t.Run(tc.Name, func(t *testing.T) {
			switch tc.Op {
			case "decide":
				trigger, err := ParseTrigger(tc.Trigger)
				if err != nil {
					t.Fatalf("trigger: %v", err)
				}
				got, err := Decide(trigger, tc.Supervised, tc.Container)
				if err != nil {
					t.Fatalf("Decide: %v", err)
				}
				if tc.ExpectPlan == nil {
					t.Fatalf("decide case %q has no plan expectation", tc.Name)
				}
				if got != *tc.ExpectPlan {
					t.Fatalf("Decide(%s, supervised=%t, container=%t) = %+v, want %+v",
						tc.Trigger, tc.Supervised, tc.Container, got, *tc.ExpectPlan)
				}
			case "exit_code":
				checkExitCodeCase(t, tc)
			case "hard_exit":
				if tc.ExpectAction == "" {
					t.Fatalf("hard_exit case %q has no action expectation", tc.Name)
				}
				got := ResolveHardExitAction(tc.SuccessorIdentity, tc.NewerLiveGeneration, tc.SystemdManaged, tc.MainpidHandoverDone)
				if string(got) != tc.ExpectAction {
					t.Fatalf("ResolveHardExitAction(%q, newer_live=%t, managed=%t, handover=%t) = %q, want %q",
						tc.SuccessorIdentity, tc.NewerLiveGeneration, tc.SystemdManaged, tc.MainpidHandoverDone, got, tc.ExpectAction)
				}
			case "hard_exit_runner":
				if tc.ExpectAction == "" {
					t.Fatalf("hard_exit_runner case %q has no action expectation", tc.Name)
				}
				got := ResolveRunnerHardExit(tc.SuccessorStarted, tc.SuccessorIdentity, tc.NewerLiveGeneration, tc.SystemdManaged, tc.MainpidTransferSucceeds)
				if string(got) != tc.ExpectAction {
					t.Fatalf("ResolveRunnerHardExit(started=%t, %q, mirror_newer=%t, managed=%t, transfer=%t) = %q, want %q",
						tc.SuccessorStarted, tc.SuccessorIdentity, tc.NewerLiveGeneration, tc.SystemdManaged, tc.MainpidTransferSucceeds, got, tc.ExpectAction)
				}
			case "hard_exit_code":
				code, exited := HardExitCode(HardExitAction(tc.Action), tc.ArmedExitCode)
				if exited != tc.ExpectExited || (tc.ExpectExited && code != *tc.ExpectCode) {
					t.Fatalf("HardExitCode(%q, armed=%d) = (%d, exited=%t); want exited=%t code=%d",
						tc.Action, tc.ArmedExitCode, code, exited, tc.ExpectExited, deref(tc.ExpectCode))
				}
			case "stopping_notify":
				if tc.ExpectNotify == nil {
					t.Fatalf("stopping_notify case %q has no notify expectation", tc.Name)
				}
				got := NotifyStoppingOnAction(ResolveHardExitAction(
					tc.SuccessorIdentity, tc.NewerLiveGeneration,
					tc.SystemdManaged, tc.MainpidHandoverDone))
				if got != *tc.ExpectNotify {
					t.Fatalf("NotifyStoppingOnAction(ResolveHardExitAction(%q, newer_live=%t, managed=%t, handover=%t)) = %t, want %t",
						tc.SuccessorIdentity, tc.NewerLiveGeneration, tc.SystemdManaged,
						tc.MainpidHandoverDone, got, *tc.ExpectNotify)
				}
			case "delegation_block":
				if tc.ExpectBlocks == nil {
					t.Fatalf("delegation_block case %q has no blocks expectation", tc.Name)
				}
				got := DelegationBlocksRestart(tc.Status, tc.External, tc.AgeSeconds)
				if got != *tc.ExpectBlocks {
					t.Fatalf("DelegationBlocksRestart(%q, external=%t, finalizing for %vs) = %t, want %t",
						tc.Status, tc.External, tc.AgeSeconds, got, *tc.ExpectBlocks)
				}
			case "completion_hold":
				if tc.ExpectLive == nil {
					t.Fatalf("completion_hold case %q has no live expectation", tc.Name)
				}
				got := CompletionHoldLive(tc.AgeSeconds, tc.MaxSeconds)
				if got != *tc.ExpectLive {
					t.Fatalf("CompletionHoldLive(age=%v, max=%v) = %t, want %t",
						tc.AgeSeconds, tc.MaxSeconds, got, *tc.ExpectLive)
				}
			case "accepted_result":
				if got := SettleAcceptedResult(tc.Turn, tc.EventEnded); got != tc.ExpectSettlement {
					t.Fatalf("SettleAcceptedResult(%q, ended=%t) = %q, want %q",
						tc.Turn, tc.EventEnded, got, tc.ExpectSettlement)
				}
			case "held_adapter":
				checkHeldAdapterCase(t, tc)
			case "stopping_ping":
				checkStoppingPingCase(t, tc)
			case "mainpid_datagram", "feed_start", "watchdog_tick":
				checkWatchdogCase(t, tc)
			case "planned_exit_pass":
				checkPlannedExitCase(t, tc)
			case "take_back", "retry_pause":
				checkTakeBackCase(t, tc)
			case "hold_trace":
				checkHoldTraceCase(t, tc)
			default:
				t.Fatalf("unknown op %q", tc.Op)
			}
		})
	}
}

func checkExitCodeCase(t *testing.T, tc sharedCase) {
	t.Helper()
	if tc.ProbeFailed {
		checkProbeFailedCase(t, tc)
		return
	}
	got := ResolveExitCode(tc.RestartRequested, tc.ViaService, tc.SuccessorStarted, tc.Supervised, tc.NewerLiveGeneration)
	special := tc.ExpectExitCode != nil
	if got.Special != special || (special && got.Code != *tc.ExpectExitCode) {
		t.Fatalf("ResolveExitCode(restart=%t, via_service=%t, successor=%t, supervised=%t, newer_live=%t) = %+v, want exit %d special=%t",
			tc.RestartRequested, tc.ViaService, tc.SuccessorStarted, tc.Supervised, tc.NewerLiveGeneration, got, deref(tc.ExpectExitCode), special)
	}
}

func checkProbeFailedCase(t *testing.T, tc sharedCase) {
	t.Helper()
	got, err := ResolveExitCodeProbeFailed(tc.RestartRequested, tc.ViaService, tc.SuccessorStarted, tc.Supervised)
	if tc.ExpectProbeError {
		if !errors.Is(err, ErrProbeUnanswered) {
			t.Fatalf("ResolveExitCodeProbeFailed(%+v) = %+v, %v; want ErrProbeUnanswered", tc, got, err)
		}
		return
	}
	if err != nil {
		t.Fatalf("ResolveExitCodeProbeFailed(%+v): unexpected error %v", tc, err)
	}
	special := tc.ExpectExitCode != nil
	if got.Special != special || (special && got.Code != *tc.ExpectExitCode) {
		t.Fatalf("ResolveExitCodeProbeFailed(%+v) = %+v, want exit %d special=%t",
			tc, got, deref(tc.ExpectExitCode), special)
	}
}

// TestProbeFailureNeverKillsStartedSuccessor is the bug this path exists
// for: a broken newer-generation probe must never turn a started successor's
// handover into the service restart (75) that kills it with the unit.
func TestProbeFailureNeverKillsStartedSuccessor(t *testing.T) {
	for _, viaService := range []bool{false, true} {
		for _, supervised := range []bool{false, true} {
			if !viaService && !supervised {
				continue // unsupervised manual restart: the successor owns the home, exit is clean
			}
			got, err := ResolveExitCodeProbeFailed(true, viaService, true, supervised)
			if err != nil || got.Code != OverlapRestartExitCode || !got.Special {
				t.Fatalf("via_service=%t supervised=%t: got %+v, %v; want exit %d",
					viaService, supervised, got, err, OverlapRestartExitCode)
			}
		}
	}
}

// TestProbeFailureFailsOnlyWhereProbeDecides pins the probe-failed path
// against ResolveExitCode over the full input space: it fails exactly where
// the two probe answers disagree, and it never invents a code that neither
// answer would give.
func TestProbeFailureFailsOnlyWhereProbeDecides(t *testing.T) {
	for _, restartRequested := range []bool{false, true} {
		for _, viaService := range []bool{false, true} {
			for _, successorStarted := range []bool{false, true} {
				for _, supervised := range []bool{false, true} {
					absent := ResolveExitCode(restartRequested, viaService, successorStarted, supervised, false)
					present := ResolveExitCode(restartRequested, viaService, successorStarted, supervised, true)
					got, err := ResolveExitCodeProbeFailed(restartRequested, viaService, successorStarted, supervised)
					if (absent != present) != errors.Is(err, ErrProbeUnanswered) {
						t.Fatalf("restart=%t via_service=%t successor=%t supervised=%t: err=%v, answers %+v vs %+v",
							restartRequested, viaService, successorStarted, supervised, err, absent, present)
					}
					if err == nil && got != absent {
						t.Fatalf("probe-irrelevant decision diverged: got %+v, want %+v", got, absent)
					}
				}
			}
		}
	}
}

func deref(p *int) int {
	if p == nil {
		return 0
	}
	return *p
}

// TestTriggerNeverChangesTransport is the core invariant: the update signal
// must ride the same transport as a user restart under identical host
// conditions. The update path regressed on exactly this — a hardcoded
// via_service left manual hosts draining successor-less.
func TestTriggerNeverChangesTransport(t *testing.T) {
	for _, supervised := range []bool{false, true} {
		for _, container := range []bool{false, true} {
			userPlan, err := Decide(TriggerUser, supervised, container)
			if err != nil {
				t.Fatalf("Decide(user): %v", err)
			}
			signalPlan, err := Decide(TriggerUpdateSignal, supervised, container)
			if err != nil {
				t.Fatalf("Decide(update_signal): %v", err)
			}
			if userPlan != signalPlan {
				t.Fatalf("transport drifted across triggers at supervised=%t container=%t: user=%+v update_signal=%+v",
					supervised, container, userPlan, signalPlan)
			}
		}
	}
}

// TestPlanInternalConsistency pins the structural relations between the
// flags rather than each value in isolation: detached is via_service's
// complement (exactly one replacement owner), and a successor is expected
// everywhere except the container-without-service-manager exit.
func TestPlanInternalConsistency(t *testing.T) {
	for _, supervised := range []bool{false, true} {
		for _, container := range []bool{false, true} {
			plan, err := Decide(TriggerUser, supervised, container)
			if err != nil {
				t.Fatalf("Decide: %v", err)
			}
			if plan.Detached == plan.ViaService {
				t.Fatalf("detached must complement via_service, got %+v", plan)
			}
			if want := supervised || !plan.ViaService; plan.SpawnsSuccessor != want {
				t.Fatalf("spawns_successor = %t, want %t (supervised=%t container=%t)",
					plan.SpawnsSuccessor, want, supervised, container)
			}
		}
	}
}

// TestExitCodeExactlyOneReplacement pins the teardown invariant: a special
// exit code is emitted only when a manager must act (relaunch us, or stand
// down for our successor); every unsupervised outcome exits cleanly because
// the successor or detached replay already owns the home.
func TestExitCodeExactlyOneReplacement(t *testing.T) {
	for _, restartRequested := range []bool{false, true} {
		for _, viaService := range []bool{false, true} {
			for _, successorStarted := range []bool{false, true} {
				for _, supervised := range []bool{false, true} {
					for _, newerLive := range []bool{false, true} {
						got := ResolveExitCode(restartRequested, viaService, successorStarted, supervised, newerLive)
						switch {
						case !restartRequested || (!viaService && !(successorStarted && supervised)):
							if got.Special {
								t.Fatalf("unsupervised outcome must exit cleanly, got %+v (via_service=%t successor=%t supervised=%t)",
									got, viaService, successorStarted, supervised)
							}
						case successorStarted:
							if !got.Special || got.Code != OverlapRestartExitCode {
								t.Fatalf("successor handover must exit %d, got %+v", OverlapRestartExitCode, got)
							}
						case viaService && newerLive:
							if !got.Special || got.Code != OverlapRestartExitCode {
								t.Fatalf("newer live generation must keep the overlap exit %d, got %+v", OverlapRestartExitCode, got)
							}
						default:
							if !got.Special || got.Code != ServiceRestartExitCode {
								t.Fatalf("service restart must exit %d, got %+v", ServiceRestartExitCode, got)
							}
						}
					}
				}
			}
		}
	}
}

// TestUnknownTriggerFails pins boundary validation: an unrecognized door is
// a caller bug, never a guessed transport.
func TestUnknownTriggerFails(t *testing.T) {
	for _, raw := range []string{"", "pause_for_update", "cron", "USER"} {
		if _, err := ParseTrigger(raw); err == nil {
			t.Fatalf("ParseTrigger(%q) unexpectedly succeeded", raw)
		}
		if _, err := Decide(Trigger(raw), false, false); err == nil {
			t.Fatalf("Decide(%q) unexpectedly succeeded", raw)
		}
	}
}

// hardExitRow is one named cell of the exhaustive hard-exit decision space.
// The shared table (testdata/restart_cases.json) carries the representative
// rows both twins run; this table walks the FULL space — every identity ×
// newer-live × managed × handover combination — because the failure this
// decision guards against (a backstop exit that kills a live successor's
// cgroup) is one wrong cell away, and cells the shared table happens not to
// list drift silently.
type hardExitRow struct {
	identity     string
	newerLive    bool
	managed      bool
	handoverDone bool
	want         HardExitAction
	why          string
}

var hardExitSpace = []hardExitRow{
	// LIVE successor: the line is carried; the only question is whether the
	// supervisor can be told about it safely.
	{identity: "live", newerLive: false, managed: false, handoverDone: false, want: HardExitOverlap,
		why: "unmanaged (hub-spawn) successor needs no MAINPID transfer: 76 is safe at once"},
	{identity: "live", newerLive: false, managed: false, handoverDone: true, want: HardExitOverlap,
		why: "handover flag is irrelevant for an unmanaged successor"},
	{identity: "live", newerLive: true, managed: false, handoverDone: false, want: HardExitOverlap,
		why: "own live successor decides; a newer generation changes nothing"},
	{identity: "live", newerLive: true, managed: false, handoverDone: true, want: HardExitOverlap,
		why: "own live successor decides; a newer generation changes nothing"},
	{identity: "live", newerLive: false, managed: true, handoverDone: false, want: HardExitPark,
		why: "the incident cell: armed codes kill the cgroup, 76 without transfer strands an untracked successor — park and retry"},
	{identity: "live", newerLive: true, managed: true, handoverDone: false, want: HardExitPark,
		why: "a newer generation does not make an un-transferred unit successor safe to abandon"},
	{identity: "live", newerLive: false, managed: true, handoverDone: true, want: HardExitOverlap,
		why: "transfer landed and identity re-verified: the supervisor stands down for the successor"},
	{identity: "live", newerLive: true, managed: true, handoverDone: true, want: HardExitOverlap,
		why: "transfer landed and identity re-verified: the supervisor stands down for the successor"},
	// UNKNOWN successor: never guessed about in either direction.
	{identity: "unknown", newerLive: false, managed: false, handoverDone: false, want: HardExitPark,
		why: "unfingerprintable PID: exiting risks killing (or duplicating) a successor we cannot name"},
	{identity: "unknown", newerLive: false, managed: false, handoverDone: true, want: HardExitPark,
		why: "a handover receipt for a PID we cannot fingerprint proves nothing"},
	{identity: "unknown", newerLive: false, managed: true, handoverDone: false, want: HardExitPark,
		why: "management status of an unverifiable successor is not evidence"},
	{identity: "unknown", newerLive: false, managed: true, handoverDone: true, want: HardExitPark,
		why: "management status of an unverifiable successor is not evidence"},
	{identity: "unknown", newerLive: true, managed: false, handoverDone: false, want: HardExitPark,
		why: "park is the only action that cannot kill the possibly-live successor"},
	{identity: "unknown", newerLive: true, managed: false, handoverDone: true, want: HardExitPark,
		why: "park is the only action that cannot kill the possibly-live successor"},
	{identity: "unknown", newerLive: true, managed: true, handoverDone: false, want: HardExitPark,
		why: "park is the only action that cannot kill the possibly-live successor"},
	{identity: "unknown", newerLive: true, managed: true, handoverDone: true, want: HardExitPark,
		why: "park is the only action that cannot kill the possibly-live successor"},
	// DEAD or NONE: our line ended; the registry mirror decides whether a
	// NEWER generation forbids the supervisor-restart exit.
	{identity: "dead", newerLive: false, managed: false, handoverDone: false, want: HardExitRequested,
		why: "ordinary serial replacement: the supervisor's restart is wanted"},
	{identity: "dead", newerLive: false, managed: false, handoverDone: true, want: HardExitRequested,
		why: "a stale handover receipt cannot revive a dead successor"},
	{identity: "dead", newerLive: false, managed: true, handoverDone: false, want: HardExitRequested,
		why: "ordinary serial replacement: the supervisor's restart is wanted"},
	{identity: "dead", newerLive: false, managed: true, handoverDone: true, want: HardExitRequested,
		why: "ordinary serial replacement: the supervisor's restart is wanted"},
	{identity: "dead", newerLive: true, managed: false, handoverDone: false, want: HardExitOverlap,
		why: "newer generation lives: a unit restart would start a duplicate beside it"},
	{identity: "dead", newerLive: true, managed: false, handoverDone: true, want: HardExitOverlap,
		why: "newer generation lives: a unit restart would start a duplicate beside it"},
	{identity: "dead", newerLive: true, managed: true, handoverDone: false, want: HardExitPark,
		why: "newer generation shares the unit: any exit of the main PID kills it until MAINPID names it"},
	{identity: "dead", newerLive: true, managed: true, handoverDone: true, want: HardExitOverlap,
		why: "newer generation lives: a unit restart would start a duplicate beside it"},
	{identity: "none", newerLive: false, managed: false, handoverDone: false, want: HardExitRequested,
		why: "no successor ever started: the armed code stands"},
	{identity: "none", newerLive: false, managed: false, handoverDone: true, want: HardExitRequested,
		why: "no successor ever started: a handover receipt is impossible garbage"},
	{identity: "none", newerLive: false, managed: true, handoverDone: false, want: HardExitRequested,
		why: "no successor ever started: the armed code stands"},
	{identity: "none", newerLive: false, managed: true, handoverDone: true, want: HardExitRequested,
		why: "no successor ever started: the armed code stands"},
	{identity: "none", newerLive: true, managed: false, handoverDone: false, want: HardExitOverlap,
		why: "no own successor but a newer generation lives: refuse the restart exit"},
	{identity: "none", newerLive: true, managed: false, handoverDone: true, want: HardExitOverlap,
		why: "no own successor but a newer generation lives: refuse the restart exit"},
	{identity: "none", newerLive: true, managed: true, handoverDone: false, want: HardExitPark,
		why: "newer generation shares the unit: any exit of the main PID kills it until MAINPID names it"},
	{identity: "none", newerLive: true, managed: true, handoverDone: true, want: HardExitOverlap,
		why: "no own successor but a newer generation lives: refuse the restart exit"},
}

// TestHardExitFullSpace walks every combination of the decision inputs and
// pins the action for each, with the failure mode the cell guards against.
func TestHardExitFullSpace(t *testing.T) {
	seen := map[string]bool{}
	for _, row := range hardExitSpace {
		label := row.identity
		key := label + "|" + fmt.Sprint(row.newerLive, row.managed, row.handoverDone)
		if seen[key] {
			t.Fatalf("duplicate space cell %s", key)
		}
		seen[key] = true
		got := ResolveHardExitAction(row.identity, row.newerLive, row.managed, row.handoverDone)
		if got != row.want {
			t.Fatalf("ResolveHardExitAction(%s, newer=%t, managed=%t, handover=%t) = %s, want %s (%s)",
				row.identity, row.newerLive, row.managed, row.handoverDone, got, row.want, row.why)
		}
	}
	// 4 identities × 2 × 2 × 2 = the complete space, no holes.
	if len(seen) != 32 {
		t.Fatalf("space table has %d cells, want 32", len(seen))
	}
}

// TestHardExitNeverKillsALiveSuccessor is the incident invariant stated
// directly: for NO combination of the other inputs may a LIVE successor (or
// a live newer generation with our successor gone) produce "requested" — the
// action that lets the armed code order the cgroup-killing restart.
func TestHardExitNeverKillsALiveSuccessor(t *testing.T) {
	for _, row := range hardExitSpace {
		liveLine := row.identity == "live" || (row.newerLive && (row.identity == "dead" || row.identity == "none"))
		if !liveLine {
			continue
		}
		if row.want == HardExitRequested {
			t.Fatalf("live line (%s newer=%t) must never answer requested — %s",
				row.identity, row.newerLive, row.why)
		}
	}
}

// TestRunnerLeavesALiveLineOnlyAfterItsTransfer walks every state of a
// draining runner through both halves of the backstop. While any live gateway
// shares the unit, a managed runner must not exit with any code before the
// MAINPID transfer landed: systemd answers the exit of its main PID by killing
// the rest of the unit.
func TestRunnerLeavesALiveLineOnlyAfterItsTransfer(t *testing.T) {
	const armed = 75
	booleans := []bool{false, true}
	for _, identity := range []SuccessorIdentity{IdentityLive, IdentityDead, IdentityUnknown, IdentityNone} {
		for _, newer := range booleans {
			for _, managed := range booleans {
				for _, transferred := range booleans {
					wantCode, wantExit := armed, true
					switch carried := identity == IdentityLive || newer; {
					case identity == IdentityUnknown, carried && managed && !transferred:
						wantCode, wantExit = 0, false
					case carried:
						wantCode = OverlapRestartExitCode
					}
					code, exits := HardExitCode(ResolveRunnerHardExit(
						identity != IdentityNone, string(identity), newer, managed, transferred), armed)
					if code != wantCode || exits != wantExit {
						t.Errorf("successor %s, newer=%t managed=%t transferred=%t: code %d, exits=%t; want %d, %t",
							identity, newer, managed, transferred, code, exits, wantCode, wantExit)
					}
				}
			}
		}
	}
}

// TestHardExitUnknownIdentityStringParks: identity strings come over the
// wire from the Python twin; anything unrecognized must fall to park, never
// to an exit-permitting guess.
func TestHardExitUnknownIdentityStringParks(t *testing.T) {
	for _, raw := range []string{"", "Live", "LIVE", "alive", "reused", "0"} {
		if got := ResolveHardExitAction(raw, false, false, false); got != HardExitPark {
			t.Fatalf("ResolveHardExitAction(%q) = %s, want park", raw, got)
		}
	}
}

// TestHardExitCodeNeverArmsAKillAgainstALiveSuccessor pins the mapping half
// of the invariant: whatever the backstop was armed with (1 from the
// shutdown watchdog, 75 from the loop-liveness watchdog — both order the
// cgroup-killing restart), an "overlap" action must translate to the
// handover code, and a "park" action must not exit at all. Only "requested"
// lets the armed code through.
func TestHardExitCodeNeverArmsAKillAgainstALiveSuccessor(t *testing.T) {
	for _, armed := range []int{0, 1, 75, 78, 255} {
		if code, exited := HardExitCode(HardExitOverlap, armed); !exited || code != OverlapRestartExitCode {
			t.Fatalf("overlap with armed=%d = (%d, exited=%t); want (%d, true)",
				armed, code, exited, OverlapRestartExitCode)
		}
		if _, exited := HardExitCode(HardExitPark, armed); exited {
			t.Fatalf("park with armed=%d must not exit", armed)
		}
		if code, exited := HardExitCode(HardExitRequested, armed); !exited || code != armed {
			t.Fatalf("requested with armed=%d = (%d, exited=%t); want (%d, true)",
				armed, code, exited, armed)
		}
	}
}

// TestHardExitCodeUnknownActionParks: an unrecognized action string must
// fall to park, mirroring ResolveHardExitAction's treatment of unknown
// identities — the cost of parking is a stuck backstop, the cost of a wrong
// exit is a killed successor.
func TestHardExitCodeUnknownActionParks(t *testing.T) {
	for _, raw := range []string{"", "OVERLAP", "restart", "exit"} {
		if _, exited := HardExitCode(HardExitAction(raw), 1); exited {
			t.Fatalf("HardExitCode(%q, 1) must not exit", raw)
		}
	}
}

// TestHardExitAgreesWithPlannedExit is the two-doors invariant: the
// planned-exit decision (what a RETURNING teardown exits with) and the
// hard-exit decision (what a firing backstop does instead) read the same
// runner state, so wherever the planned exit protects a live successor
// (overlap 76), the hard exit must protect it too (overlap or park — never
// "requested"). A divergence would mean one of the two doors can still kill
// the successor the other door promised to keep.
func TestHardExitAgreesWithPlannedExit(t *testing.T) {
	for _, row := range hardExitSpace {
		// Reconstruct the planned-exit inputs from the row's world:
		// a restart was requested on the service route, a successor was
		// started iff we have an identity answer, supervision is implied
		// by systemdManaged, and the mirror probe answers newerLive.
		successorStarted := row.identity == "live" || row.identity == "unknown"
		planned := ResolveExitCode(true, true, successorStarted, true, row.newerLive)
		protected := planned.Special && planned.Code == OverlapRestartExitCode
		if protected && row.want == HardExitRequested {
			t.Fatalf("planned exit protects (%s newer=%t → 76) but hard exit answers requested — %s",
				row.identity, row.newerLive, row.why)
		}
	}
}

// TestSharedTableNamesEveryOp guards the parity document itself: every op
// the twins and cmd/restartplan dispatch on must carry rows in the shared
// table, and no row may name an op outside that set. The Python contract
// test only runs table rows — an op without rows would ship invisible to
// the parity net, and a typo'd op field would silently exercise nothing.
func TestSharedTableNamesEveryOp(t *testing.T) {
	ops := map[string]bool{
		"decide": false, "exit_code": false,
		"hard_exit": false, "hard_exit_runner": false, "hard_exit_code": false,
		"stopping_notify": false, "stopping_ping": false,
		"held_adapter":     false,
		"mainpid_datagram": false, "feed_start": false, "watchdog_tick": false,
		"planned_exit_pass": false,
		"delegation_block":  false, "completion_hold": false, "accepted_result": false,
		"take_back": false, "retry_pause": false, "hold_trace": false,
	}
	for _, tc := range loadSharedCases(t) {
		if _, known := ops[tc.Op]; !known {
			t.Fatalf("case %s names op %q, which no twin dispatches on", tc.Name, tc.Op)
		}
		ops[tc.Op] = true
	}
	for op, seen := range ops {
		if !seen {
			t.Fatalf("shared table has no %q rows — the op ships without parity coverage", op)
		}
	}
}

// TestSharedTableCoversEveryHardExitInput guards the hard-exit rows the
// same way: every documented successor identity and every hard-exit action
// must appear in at least one row, so no input class can lose its
// Python-parity pin by a row being dropped (the identities are the
// /proc answers, the actions are what a firing backstop may do).
func TestSharedTableCoversEveryHardExitInput(t *testing.T) {
	identities := map[string]bool{
		string(IdentityLive): false, string(IdentityDead): false,
		string(IdentityUnknown): false, string(IdentityNone): false,
	}
	actions := map[string]bool{
		string(HardExitRequested): false,
		string(HardExitOverlap):   false,
		string(HardExitPark):      false,
	}
	for _, tc := range loadSharedCases(t) {
		if tc.Op == "hard_exit" || tc.Op == "hard_exit_runner" {
			identities[tc.SuccessorIdentity] = true
		}
		if tc.Op == "hard_exit_code" {
			actions[tc.Action] = true
		}
	}
	for identity, seen := range identities {
		if !seen {
			t.Fatalf("shared table has no hard_exit row for identity %q", identity)
		}
	}
	for action, seen := range actions {
		if !seen {
			t.Fatalf("shared table has no hard_exit_code row for action %q", action)
		}
	}
}

// TestNotifyStoppingMatchesHardExitFullSpace walks the complete hard-exit
// space and pins the derivation: the stop notification is permitted
// exactly where the action is "requested" — everywhere a live line (own
// successor or newer generation) or an unfingerprintable successor makes
// any other answer, the datagram that deactivates the unit must not go
// out while the predecessor is still MAINPID (2026-11-21 incident).
func TestNotifyStoppingMatchesHardExitFullSpace(t *testing.T) {
	for _, row := range hardExitSpace {
		action := ResolveHardExitAction(row.identity, row.newerLive, row.managed, row.handoverDone)
		got := NotifyStoppingOnAction(action)
		if want := action == HardExitRequested; got != want {
			t.Fatalf("NotifyStoppingOnAction(%s for %s newer=%t managed=%t handover=%t) = %t, want %t (%s)",
				action, row.identity, row.newerLive, row.managed, row.handoverDone, got, want, row.why)
		}
	}
}

// TestNotifyStoppingIgnoresTheHandoverState pins the invariance that makes
// the stop-head gate safe to call BEFORE teardown performs the MAINPID
// transfer: managed and handover only separate overlap from park, and both
// stay silent, so no transfer state can switch the notification back on
// for a live successor.
func TestNotifyStoppingIgnoresTheHandoverState(t *testing.T) {
	for _, identity := range []string{"live", "unknown", "dead", "none"} {
		for _, newerLive := range []bool{false, true} {
			first := NotifyStoppingOnAction(ResolveHardExitAction(identity, newerLive, false, false))
			for _, managed := range []bool{false, true} {
				for _, handover := range []bool{false, true} {
					got := NotifyStoppingOnAction(ResolveHardExitAction(identity, newerLive, managed, handover))
					if got != first {
						t.Fatalf("handover state changed the notify answer for %s newer=%t managed=%t handover=%t: %t vs %t",
							identity, newerLive, managed, handover, got, first)
					}
				}
			}
		}
	}
}

// TestNotifyStoppingNeverDeactivatesUnderALiveLine is the incident stated
// directly: for NO combination of inputs may a live successor — or a newer
// live generation once our own successor is gone — permit STOPPING=1, the
// datagram that flipped the unit to deactivating under the successor.
func TestNotifyStoppingNeverDeactivatesUnderALiveLine(t *testing.T) {
	for _, row := range hardExitSpace {
		liveLine := row.identity == "live" || (row.newerLive && (row.identity == "dead" || row.identity == "none"))
		if !liveLine {
			continue
		}
		if NotifyStoppingOnAction(ResolveHardExitAction(row.identity, row.newerLive, row.managed, row.handoverDone)) {
			t.Fatalf("live line (%s newer=%t) must never notify stopping — %s",
				row.identity, row.newerLive, row.why)
		}
	}
}

// stoppingNotifyRow is one named cell of the resolver-level notification
// space: which successor evidence may decide whether the stop head stays
// silent, mirroring the hard_exit_runner evidence rules.
type stoppingNotifyRow struct {
	started         bool
	identity        string
	mirrorNewerLive bool
	want            bool
	why             string
}

var resolveRunnerNotifyStoppingSpace = []stoppingNotifyRow{
	{started: false, identity: "none", mirrorNewerLive: false, want: true,
		why: "no successor, no newer generation: the ordinary stop notifies systemd as before"},
	{started: false, identity: "none", mirrorNewerLive: true, want: false,
		why: "a newer generation carries the line even though we never spawned a successor"},
	{started: false, identity: "live", mirrorNewerLive: false, want: true,
		why: "started=false means no identity answer exists; the mirror alone decides"},
	{started: true, identity: "live", mirrorNewerLive: false, want: false,
		why: "the incident cell: a live successor owns the unit, and the predecessor is still MAINPID"},
	{started: true, identity: "live", mirrorNewerLive: true, want: false,
		why: "own live successor decides; the mirror is not even read"},
	{started: true, identity: "unknown", mirrorNewerLive: false, want: false,
		why: "an unfingerprintable successor is never guessed about: silence cannot kill"},
	{started: true, identity: "unknown", mirrorNewerLive: true, want: false,
		why: "the mirror cannot flip an unknown successor into a permitted stop"},
	{started: true, identity: "dead", mirrorNewerLive: false, want: true,
		why: "provably dead: serial supervisor replacement, notify like a normal stop"},
	{started: true, identity: "dead", mirrorNewerLive: true, want: false,
		why: "successor died but a newer generation lives: the line is still carried"},
	{started: true, identity: "", mirrorNewerLive: false, want: false,
		why: "an unrecognized identity string parks, and park stays silent"},
}

// TestResolveRunnerNotifyStopping pins the evidence-selection layer the
// Python runner gate (stopping_notify_permitted) mirrors: the mirror
// decides only for a dead or never-started successor; a live or
// unfingerprintable one decides alone and always stays silent.
func TestResolveRunnerNotifyStopping(t *testing.T) {
	for _, row := range resolveRunnerNotifyStoppingSpace {
		got := ResolveRunnerNotifyStopping(row.started, row.identity, row.mirrorNewerLive)
		if got != row.want {
			t.Fatalf("ResolveRunnerNotifyStopping(started=%t, %q, mirror_newer=%t) = %t, want %t (%s)",
				row.started, row.identity, row.mirrorNewerLive, got, row.want, row.why)
		}
	}
}

// TestResolveRunnerNotifyStoppingMirrorsHardExit ties the two layers
// together over the full action space: wherever the hard-exit resolver
// answers "requested" the notification is permitted, and nowhere else —
// the stop head and the backstops read the same evidence, so they can
// never disagree about whether the unit may be torn down.
func TestResolveRunnerNotifyStoppingMirrorsHardExit(t *testing.T) {
	for _, row := range hardExitSpace {
		started := row.identity != "none"
		got := ResolveRunnerNotifyStopping(started, row.identity, row.newerLive)
		if want := row.want == HardExitRequested; got != want {
			t.Fatalf("ResolveRunnerNotifyStopping(%t, %s, newer=%t) = %t, want %t (action %s — %s)",
				started, row.identity, row.newerLive, got, want, row.want, row.why)
		}
	}
}

// TestSharedTableCoversEveryStoppingNotifyOutcome guards the notification
// rows the same way the hard-exit rows are guarded: both outcomes (notify
// on an ordinary stop, silence beside a successor) must carry rows, so
// neither side of the parity pin can be dropped silently.
func TestSharedTableCoversEveryStoppingNotifyOutcome(t *testing.T) {
	seen := map[bool]bool{}
	for _, tc := range loadSharedCases(t) {
		if tc.Op != "stopping_notify" {
			continue
		}
		if tc.ExpectNotify == nil {
			t.Fatalf("stopping_notify case %q has no notify expectation", tc.Name)
		}
		seen[*tc.ExpectNotify] = true
	}
	if !seen[true] || !seen[false] {
		t.Fatalf("shared table stopping_notify rows must cover both outcomes, got notify=%t silent=%t",
			seen[true], seen[false])
	}
}

// delegationBlockRow is one named cell of the restart-pin decision space:
// which async-delegation records may hold a gateway restart open. The
// shared table carries the representative rows both twins run; this table
// walks the FULL space — every known status × external — because the
// failure this decision guards against (a restart that interrupts a live
// owned child, or one that waits forever on an external human wait) is
// one wrong cell away.
type delegationBlockRow struct {
	status   string
	external bool
	want     bool
	why      string
}

var delegationBlockSpace = []delegationBlockRow{
	{"running", false, true, "an owned child mid-run is exactly the work a restart must not interrupt"},
	{"running", true, false, "an external mission waits on a HUMAN — pinning a restart on it waits forever on a person"},
	{"stalling", false, true, "stalling is still live: the child may recover and its result still belongs to a chat"},
	{"stalling", true, false, "external records never block, whatever the status"},
	{"finalizing", false, true, "mid-finalize the runner thread is parked inside this process — stopping kills it"},
	{"finalizing", true, false, "external records never block, whatever the status"},
	{"completed", false, false, "terminal: no live runner; the completion-delivery hold owns the queued result instead"},
	{"completed", true, false, "terminal AND external"},
	{"failed", false, false, "terminal: no live runner"},
	{"failed", true, false, "terminal AND external"},
	{"interrupted", false, false, "terminal: no live runner"},
	{"interrupted", true, false, "terminal AND external"},
	{"unknown_future_status", false, false, "a status from the future must never wedge the restart machinery"},
	{"unknown_future_status", true, false, "unknown AND external"},
	{"", false, false, "an empty status carries no evidence of a live runner"},
}

// TestDelegationBlocksRestartFullSpace walks every combination of the
// decision inputs and pins the answer for each, with the failure mode the
// cell guards against.
func TestDelegationBlocksRestartFullSpace(t *testing.T) {
	for _, row := range delegationBlockSpace {
		if got := DelegationBlocksRestart(row.status, row.external, 0); got != row.want {
			t.Fatalf("DelegationBlocksRestart(%q, external=%t) = %t, want %t — %s",
				row.status, row.external, got, row.want, row.why)
		}
	}
}

// TestDelegationBlocksRestartExternalNeverBlocks is the safety invariant
// stated directly: for NO status may an external record pin the restart.
// External records (register_background_delegation, register_inline_wait)
// are driven by a human or another process — there is no runner here to
// protect, and blocking on one parks the restart indefinitely.
func TestDelegationBlocksRestartExternalNeverBlocks(t *testing.T) {
	statuses := append([]string{}, "running", "stalling", "finalizing",
		"completed", "failed", "interrupted", "unknown_future_status", "")
	for _, status := range statuses {
		if DelegationBlocksRestart(status, true, 0) {
			t.Fatalf("DelegationBlocksRestart(%q, external=true) = true — external records must never block a restart", status)
		}
	}
}

// TestOnlyFinalizingIsTimeBounded walks the bound for every live status: a
// record stuck in "finalizing" lets the restart go, while a child that has
// been running for hours still holds it.
func TestOnlyFinalizingIsTimeBounded(t *testing.T) {
	for _, seconds := range []float64{0, CompletionHoldMaxSeconds - 1, CompletionHoldMaxSeconds, 24 * 3600} {
		for status := range liveDelegationStates {
			want := status != "finalizing" || seconds < CompletionHoldMaxSeconds
			if got := DelegationBlocksRestart(status, false, seconds); got != want {
				t.Fatalf("DelegationBlocksRestart(%q, finalizing for %vs) = %t, want %t", status, seconds, got, want)
			}
		}
	}
}

// TestDelegationBlocksRestartLiveStatesMatchTheSharedTable guards the
// parity document itself: every status the shared table exercises must be
// one the Go implementation actually distinguishes, and every live status
// and every terminal status must appear in at least one row, so neither
// side of the pin can be dropped silently.
func TestDelegationBlocksRestartLiveStatesMatchTheSharedTable(t *testing.T) {
	statuses := map[string]bool{}
	for _, tc := range loadSharedCases(t) {
		if tc.Op != "delegation_block" {
			continue
		}
		if tc.ExpectBlocks == nil {
			t.Fatalf("delegation_block case %q has no blocks expectation", tc.Name)
		}
		statuses[tc.Status] = true
	}
	for _, live := range []string{"running", "stalling", "finalizing"} {
		if !statuses[live] {
			t.Fatalf("shared table has no delegation_block row for live status %q", live)
		}
	}
	for _, terminal := range []string{"completed", "failed", "interrupted"} {
		if !statuses[terminal] {
			t.Fatalf("shared table has no delegation_block row for terminal status %q", terminal)
		}
	}
}

// completionHoldRow is one named cell of the hold-window decision: does a
// completion-delivery hold of this age still pin a restart?
type completionHoldRow struct {
	age  float64
	max  float64
	want bool
	why  string
}

var completionHoldSpace = []completionHoldRow{
	{0, CompletionHoldMaxSeconds, true, "just published: the result has not left this process yet"},
	{0.001, CompletionHoldMaxSeconds, true, "microseconds in: still well inside the window"},
	{16, CompletionHoldMaxSeconds, true, "the watcher converges an unroutable row to dropped in ~16s of polls — still waiting is correct"},
	{CompletionHoldMaxSeconds - 0.001, CompletionHoldMaxSeconds, true, "the last instant before the bound"},
	{CompletionHoldMaxSeconds, CompletionHoldMaxSeconds, false, "AT the bound the hold ages out — an undeliverable completion must not pin the process forever"},
	{CompletionHoldMaxSeconds + 1, CompletionHoldMaxSeconds, false, "past the bound"},
	{10 * CompletionHoldMaxSeconds, CompletionHoldMaxSeconds, false, "far past the bound"},
	{-0.001, CompletionHoldMaxSeconds, false, "a backwards clock reads as expired, matching the Python twin's 0 <= age < max contract"},
	{-CompletionHoldMaxSeconds, CompletionHoldMaxSeconds, false, "strongly negative: expired"},
	{5, 10, true, "a custom bound is honored below it"},
	{10, 10, false, "a custom bound expires AT it"},
	{11, 10, false, "a custom bound expires past it"},
}

// TestCompletionHoldLiveFullSpace walks the window boundary and pins the
// answer for each cell, with the failure mode the cell guards against.
func TestCompletionHoldLiveFullSpace(t *testing.T) {
	for _, row := range completionHoldSpace {
		if got := CompletionHoldLive(row.age, row.max); got != row.want {
			t.Fatalf("CompletionHoldLive(age=%v, max=%v) = %t, want %t — %s",
				row.age, row.max, got, row.want, row.why)
		}
	}
}

// TestCompletionHoldBoundMatchesTheSharedTable pins the constant the
// Python twin shares: the shared table's completion_hold rows are written
// against max_seconds=300, so the Go constant must equal the bound those
// rows encode. A drift would let the two implementations disagree about
// when an undeliverable completion stops blocking a restart.
func TestCompletionHoldBoundMatchesTheSharedTable(t *testing.T) {
	for _, tc := range loadSharedCases(t) {
		if tc.Op != "completion_hold" {
			continue
		}
		if tc.MaxSeconds != CompletionHoldMaxSeconds {
			t.Fatalf("completion_hold case %q uses max_seconds=%v, but CompletionHoldMaxSeconds=%v — "+
				"the table and the twin constant must agree (the Python twin's _COMPLETION_HOLD_MAX_SECONDS is the contract)",
				tc.Name, tc.MaxSeconds, CompletionHoldMaxSeconds)
		}
	}
}

// TestCompletionHoldSharedTableCoversBothOutcomes guards the hold rows
// the same way the notification rows are guarded: both outcomes (live
// inside the window, expired at/past the bound) must carry rows, so
// neither side of the parity pin can be dropped silently.
func TestCompletionHoldSharedTableCoversBothOutcomes(t *testing.T) {
	seen := map[bool]bool{}
	for _, tc := range loadSharedCases(t) {
		if tc.Op != "completion_hold" {
			continue
		}
		if tc.ExpectLive == nil {
			t.Fatalf("completion_hold case %q has no live expectation", tc.Name)
		}
		seen[*tc.ExpectLive] = true
	}
	if !seen[true] || !seen[false] {
		t.Fatalf("shared table completion_hold rows must cover both outcomes, got live=%t expired=%t",
			seen[true], seen[false])
	}
}

// TestCompletionHoldLiveBoundaryIsExact sweeps the whole window in fine
// steps and pins the exact boundary: the hold is live on [0, max) and
// expired everywhere else. A boundary drift of one step either way is
// exactly the failure the Python twin's contract test would then catch
// only in one direction — this keeps both directions honest.
func TestCompletionHoldLiveBoundaryIsExact(t *testing.T) {
	const max = CompletionHoldMaxSeconds
	// Ages below the window, inside it, and past it, at quarter-second
	// resolution around the interesting edges and coarser in the middle.
	for age := -1.0; age <= max+1.0; age += 0.25 {
		want := age >= 0 && age < max
		if got := CompletionHoldLive(age, max); got != want {
			t.Fatalf("CompletionHoldLive(age=%v, max=%v) = %t, want %t — the window must be [0, max)",
				age, max, got, want)
		}
	}
}

// TestCompletionHoldLiveHonorsAnyBound pins the decision for bounds other
// than the shared 300s constant: the caller's bound is the contract, the
// constant is only its default. Zero and tiny bounds degenerate correctly
// (nothing is ever live when max <= 0, and only [0, max) is live
// otherwise).
func TestCompletionHoldLiveHonorsAnyBound(t *testing.T) {
	for _, bound := range []float64{0, 0.5, 1, 7.25, 60, 300, 3600} {
		if CompletionHoldLive(0, bound) != (bound > 0) {
			t.Fatalf("CompletionHoldLive(age=0, max=%v) = %t, want %t — a positive bound must admit age zero",
				bound, !CompletionHoldLive(0, bound), bound > 0)
		}
		if CompletionHoldLive(bound, bound) {
			t.Fatalf("CompletionHoldLive(age=max=%v) = true — the hold must expire AT its bound", bound)
		}
		if bound > 0 && !CompletionHoldLive(bound/2, bound) {
			t.Fatalf("CompletionHoldLive(age=%v, max=%v) = false — mid-window must be live", bound/2, bound)
		}
		if CompletionHoldLive(-0.001, bound) {
			t.Fatalf("CompletionHoldLive(age=-0.001, max=%v) = true — negative ages are expired", bound)
		}
	}
}

// TestDelegationBlocksRestartLiveStatesAreThePythonContract pins the
// status set the decision distinguishes against the Python twin's
// _LIVE_STATES: exactly running/stalling/finalizing are live, and the
// shared table must exercise every one of them plus the terminal states
// the producer actually writes. A status added on one side only would
// split the twins' answers for a real record.
func TestDelegationBlocksRestartLiveStatesAreThePythonContract(t *testing.T) {
	live := map[string]bool{"running": true, "stalling": true, "finalizing": true}
	terminal := map[string]bool{"completed": true, "failed": true, "interrupted": true}
	for status := range live {
		if !DelegationBlocksRestart(status, false, 0) {
			t.Fatalf("live status %q does not block — the restart would interrupt a running child", status)
		}
	}
	for status := range terminal {
		if DelegationBlocksRestart(status, false, 0) {
			t.Fatalf("terminal status %q blocks — a restart would wait on a dead child", status)
		}
	}
	// Case and whitespace sensitivity: the producer writes exact lowercase
	// tokens; a near-miss must not be treated as live.
	for _, near := range []string{"Running", "RUNNING", " running", "running ", "running\u0000"} {
		if DelegationBlocksRestart(near, false, 0) {
			t.Fatalf("near-miss status %q blocks — statuses are exact tokens, not fuzzy matches", near)
		}
	}
}

// TestOutcomeReleasesHoldFullSpace pins the settle contract for every named
// outcome plus the fail-safe default: only a row this process is done with
// frees the restart. Each non-releasing row names the delivery it still owes.
func TestOutcomeReleasesHoldFullSpace(t *testing.T) {
	for _, tc := range []struct {
		outcome  DeliveryOutcome
		releases bool
	}{
		{OutcomeDelivered, true},     // rail ack / inline settle — row terminal
		{OutcomeDropped, true},       // gone target / attempt cap — row terminal
		{OutcomeReturned, true},      // the turn never started — any running gateway takes it back
		{OutcomeRetry, false},        // pending again: delivery still owed
		{OutcomeDeferred, false},     // pending again: delivery still owed
		{OutcomeTakeoverLost, false}, // a live rail consumer still owes it
	} {
		if got := OutcomeReleasesHold(tc.outcome); got != tc.releases {
			t.Fatalf("OutcomeReleasesHold(%q) = %t, want %t", tc.outcome, got, tc.releases)
		}
	}
	// An outcome string from the future must never silently free a restart
	// that may still be carrying an undelivered result.
	for _, raw := range []DeliveryOutcome{"", "Delivered", "DELIVERED", "pending", "unknown"} {
		if OutcomeReleasesHold(raw) {
			t.Fatalf("OutcomeReleasesHold(%q) = true — unrecognized outcomes keep the hold", raw)
		}
	}
}

// holdTestLedger returns a ledger plus a setter for its fake monotonic
// clock, so tests pin exact hold ages while Register and LiveCount
// sample the clock under the mutex exactly as the Python twin does.
func holdTestLedger() (*CompletionHoldLedger, func(float64)) {
	var now float64
	l := newCompletionHoldLedger(func() float64 { return now })
	return l, func(t float64) { now = t }
}

// TestCompletionHoldLedgerRegisterSettleCount is the lifecycle spine:
// publication pins, a terminal settle releases, and the restart count
// tracks both. This is the defect-1 order — register BEFORE the consumer
// can settle — and it must leave no pin.
func TestCompletionHoldLedgerRegisterSettleCount(t *testing.T) {
	l, setNow := holdTestLedger()
	const id = "deleg_1"
	setNow(1000.0)
	l.Register(id)
	if got := l.LiveCount(); got != 1 {
		t.Fatalf("after register: LiveCount = %d, want 1 — a published completion must pin the restart", got)
	}
	// Non-terminal transitions keep the pin: the row is pending again and
	// the completion is still owed a delivery.
	for _, outcome := range []DeliveryOutcome{OutcomeRetry, OutcomeDeferred, OutcomeTakeoverLost} {
		if l.Settle(id, outcome) {
			t.Fatalf("Settle(%q) released — %s leaves the row pending", outcome, outcome)
		}
		if got := l.LiveCount(); got != 1 {
			t.Fatalf("after %s: LiveCount = %d, want 1 — delivery is still owed", outcome, got)
		}
	}
	if !l.Settle(id, OutcomeDelivered) {
		t.Fatal("delivered settle did not release — the restart would wait on a delivered result")
	}
	if got := l.LiveCount(); got != 0 {
		t.Fatalf("after delivered settle: LiveCount = %d, want 0", got)
	}
	// A second settle of the same id cannot resurrect or double-release:
	// the claim machinery is exactly-once, so this only guards idempotence.
	if l.Settle(id, OutcomeDelivered) {
		t.Fatal("re-settle released again — a settled pin is gone, not re-releasable")
	}
}

// TestCompletionHoldLedgerDroppedSettleReleases pins the other terminal
// outcome: a permanently-gone target and the exhausted attempt budget both
// free the restart exactly like a delivered ack.
func TestCompletionHoldLedgerDroppedSettleReleases(t *testing.T) {
	l, setNow := holdTestLedger()
	setNow(1000.0)
	l.Register("deleg_drop")
	if !l.Settle("deleg_drop", OutcomeDropped) {
		t.Fatal("dropped settle did not release — a terminally dropped completion must free the restart")
	}
	if got := l.LiveCount(); got != 0 {
		t.Fatalf("after dropped settle: LiveCount = %d, want 0", got)
	}
}

// TestCompletionHoldLedgerSettleBeforeRegisterIsANoOp pins the ordering
// contract's safe half: a settle that lands BEFORE the register (the
// consumer popped and settled inside the queue put) is a no-op, so when
// the register-before-put order is honoured the pin is gone; the no-op is
// what makes that order safe rather than racy.
func TestCompletionHoldLedgerSettleBeforeRegisterIsANoOp(t *testing.T) {
	l, setNow := holdTestLedger()
	setNow(1000.0)
	if l.Settle("deleg_early", OutcomeDelivered) {
		t.Fatal("settle of an unregistered id released — there is no pin to release")
	}
	if got := l.LiveCount(); got != 0 {
		t.Fatalf("LiveCount = %d, want 0 — a phantom settle must not create state", got)
	}
}

// TestCompletionHoldLedgerEmptyIdPinsNothing mirrors the Python twin's
// guard: a legacy event with no delegation id takes no hold, and settling
// it cannot touch other pins.
func TestCompletionHoldLedgerEmptyIdPinsNothing(t *testing.T) {
	l, setNow := holdTestLedger()
	setNow(1000.0)
	l.Register("")
	if got := l.LiveCount(); got != 0 {
		t.Fatalf("LiveCount = %d, want 0 — an empty id must not pin the restart", got)
	}
	l.Register("deleg_real")
	if l.Settle("", OutcomeDelivered) {
		t.Fatal("settle of the empty id released — there is no such pin")
	}
	if got := l.LiveCount(); got != 1 {
		t.Fatalf("LiveCount = %d, want 1 — settling an empty id must not touch real pins", got)
	}
}

// TestAcceptedResultHoldsUntilItsTurnIsKnown walks one accepted completion
// through every end its turn can have: the pin must outlive the acceptance,
// and every end must free the restart, delivered or not.
func TestAcceptedResultHoldsUntilItsTurnIsKnown(t *testing.T) {
	for _, turn := range []TurnOutcome{TurnStarted, TurnFailed, TurnCancelled, TurnRefused, "from_the_future"} {
		l, setNow := holdTestLedger()
		setNow(1000.0)
		// Restored from an earlier process: nothing was published here.
		if !l.Accept("deleg_restored") {
			t.Fatal("Accept took no pin — a restored result would be invisible to the restart")
		}
		if got := l.LiveCount(); got != 1 {
			t.Fatalf("accepted, turn unknown: LiveCount = %d, want 1", got)
		}
		if ended := SettleAcceptedResult(turn, true); ended != OutcomeReturned || !OutcomeReleasesHold(ended) {
			t.Fatalf("unsettled at the event's end after %q: %q, want a return that frees the restart", turn, ended)
		}
		settlement := SettleAcceptedResult(turn, false)
		if delivered := settlement == OutcomeDelivered; delivered != (turn == TurnStarted) {
			t.Fatalf("SettleAcceptedResult(%q) = %q — only a started turn delivers the result", turn, settlement)
		}
		if !l.Settle("deleg_restored", settlement) || l.LiveCount() != 0 {
			t.Fatalf("turn %q settled as %q but still holds the restart", turn, settlement)
		}
	}
}

// TestAcceptNeverExtendsTheBound pins the 300s limit across acceptance: a
// result published long ago and accepted late still ages out on its
// publication time, and repeated acceptance cannot push the bound back.
func TestAcceptNeverExtendsTheBound(t *testing.T) {
	l, setNow := holdTestLedger()
	setNow(1000.0)
	l.Register("deleg_late")
	setNow(1000.0 + CompletionHoldMaxSeconds - 1)
	if l.Accept("deleg_late") {
		t.Fatal("Accept replaced the publication pin — its age, and so the bound, would restart")
	}
	setNow(1000.0 + CompletionHoldMaxSeconds)
	if got := l.LiveCount(); got != 0 {
		t.Fatalf("LiveCount at the publication bound = %d, want 0", got)
	}
	if l.Accept("") || l.LiveCount() != 0 {
		t.Fatal("an empty id must not pin the restart")
	}
}

// TestReturnedResultResumesItsClockWhenReaccepted follows a result whose turn
// was refused back onto the queue. The return frees the restart; accepting the
// result again holds the restart for the new turn, but only for what is left
// of the first window, and not at all once that is over.
func TestReturnedResultResumesItsClockWhenReaccepted(t *testing.T) {
	l, setNow := holdTestLedger()
	setNow(1000.0)
	l.Register("deleg_refused")
	if !l.Settle("deleg_refused", SettleAcceptedResult(TurnRefused, false)) || l.LiveCount() != 0 {
		t.Fatal("a refused turn must hand the result back and free the restart")
	}
	setNow(1000.0 + CompletionHoldMaxSeconds - 1)
	if !l.Accept("deleg_refused") {
		t.Fatal("Accept took no pin — the retried turn would be invisible to the restart")
	}
	if got := l.LiveCount(); got != 1 {
		t.Fatalf("LiveCount inside the first window = %d, want 1 — the retried turn is owed", got)
	}
	setNow(1000.0 + CompletionHoldMaxSeconds)
	if got := l.LiveCount(); got != 0 {
		t.Fatalf("LiveCount at the publication's bound = %d, want 0 — acceptance must not restart the clock", got)
	}
	l.Settle("deleg_refused", OutcomeReturned)
	if l.Accept("deleg_refused"); l.LiveCount() != 0 {
		t.Fatal("a result accepted after its window must not hold the restart again")
	}
}

// TestCompletionHoldLedgerExpiryForgetsOnlyThePin pins the bounded-hold
// contract: an undeliverable completion ages out of the count, so a late
// settle afterwards frees nothing (the durable row stays pending in the
// Python twin until a gateway delivers it).
func TestCompletionHoldLedgerExpiryForgetsOnlyThePin(t *testing.T) {
	l, setNow := holdTestLedger()
	setNow(1000.0)
	l.Register("deleg_old")
	setNow(1000.0 + CompletionHoldMaxSeconds - 1)
	l.Register("deleg_fresh")
	setNow(1000.0 + CompletionHoldMaxSeconds)
	if got := l.LiveCount(); got != 1 {
		t.Fatalf("LiveCount at bound = %d, want 1 — only the fresh pin still counts", got)
	}
	// The expired pin holds nothing, so a late settle of it releases nothing;
	// the fresh pin is untouched by the expiry.
	if l.Settle("deleg_old", OutcomeDelivered) {
		t.Fatal("late settle of an expired pin released — it held nothing any more")
	}
	if !l.Settle("deleg_fresh", OutcomeDelivered) {
		t.Fatal("settle of the fresh pin did not release — expiry must not eat live pins")
	}
	if got := l.LiveCount(); got != 0 {
		t.Fatalf("LiveCount = %d, want 0", got)
	}
}

// TestCompletionHoldLedgerReregisterRestartsTheWindow pins the overwrite
// semantics of a repeated publication for the same id: the pin's age
// restarts, matching the overwrite in the Python twin's enqueue_held.
func TestCompletionHoldLedgerReregisterRestartsTheWindow(t *testing.T) {
	l, setNow := holdTestLedger()
	const id = "deleg_republish"
	setNow(1000.0)
	l.Register(id)
	setNow(1000.0 + CompletionHoldMaxSeconds - 1)
	l.Register(id)
	setNow(1000.0 + CompletionHoldMaxSeconds + 1)
	if got := l.LiveCount(); got != 1 {
		t.Fatalf("LiveCount = %d, want 1 — re-registration restarts the hold window", got)
	}
}

// TestCompletionHoldLedgerCountSamplesClockUnderTheLock is the Go twin of
// the Python regression (a hold registered between the count's clock
// sample and its lock was pruned by the resulting negative age): the
// count samples the ledger clock UNDER the mutex, so a registration can
// never land between the sample and the sweep. Forced deterministically
// (channels, no sleeps): the first clock read — the count's sample —
// starts a publisher whose Register must block on the mutex until the
// sweep finishes, then gets stamped by the second read.
func TestCompletionHoldLedgerCountSamplesClockUnderTheLock(t *testing.T) {
	started := make(chan struct{})
	registered := make(chan struct{})
	calls := 0
	var l *CompletionHoldLedger
	l = newCompletionHoldLedger(func() float64 {
		calls++
		if calls == 1 {
			// The count's sample: a publisher's registration lands
			// concurrently. Under the mutex it cannot complete before
			// the sweep; the pin it then stamps (second read, t=101)
			// survives the count it raced.
			go func() {
				close(started)
				l.Register("deleg_race")
				close(registered)
			}()
			<-started
			return 100.0
		}
		return 101.0
	})
	if got := l.LiveCount(); got != 0 {
		t.Fatalf("first LiveCount = %d, want 0 — the racing pin must land after the sweep", got)
	}
	select {
	case <-registered:
	case <-time.After(5 * time.Second):
		t.Fatal("racing Register never completed — the sample must not wedge the ledger")
	}
	if got := l.LiveCount(); got != 1 {
		t.Fatalf("second LiveCount = %d, want 1 — the racing pin survives the count it raced", got)
	}
}

// TestDefaultClockLedgerUnderConcurrentDelivery runs the ledger on its real
// clock the way a gateway does: results are published and settled on several
// threads while the restart wait counts. A pin swept by a racing count would
// let the restart drop a result, and one left behind would delay the restart.
func TestDefaultClockLedgerUnderConcurrentDelivery(t *testing.T) {
	const workers, results = 8, 500
	l := NewCompletionHoldLedger()
	var wg sync.WaitGroup
	for worker := range workers {
		wg.Add(1)
		go func(owed string) {
			defer wg.Done()
			l.Register(owed)
			for i := range results {
				id := fmt.Sprintf("%s_%d", owed, i)
				l.Register(id)
				if got := l.LiveCount(); got < 2 {
					t.Errorf("LiveCount = %d with two results of this worker undelivered", got)
				}
				if !l.Settle(id, OutcomeDelivered) {
					t.Errorf("%s lost its pin before it was delivered", id)
				}
			}
		}(fmt.Sprintf("deleg_%d", worker))
	}
	wg.Wait()
	if got := l.LiveCount(); got != workers {
		t.Fatalf("LiveCount = %d, want %d — exactly the undelivered results hold the restart", got, workers)
	}
}
