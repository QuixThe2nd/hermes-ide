package restartplan

import (
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"testing"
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
	// successor_feed inputs: whether this boot is an overlap successor whose
	// authority claim is still pending, whether the unit watchdog is
	// configured, and whether authority has been claimed; expect_stage is
	// which boot milestone feeds the watchdog.
	SuccessorPending bool   `json:"successor_pending"`
	WatchdogEnabled  bool   `json:"watchdog_enabled"`
	Authoritative    bool   `json:"authoritative"`
	ExpectStage      string `json:"expect_stage"`
	// ping_cadence inputs: the WatchdogSec interval and the expected feed
	// cadence (half the budget, floored).
	IntervalSeconds float64 `json:"interval_seconds"`
	ExpectCadence   float64 `json:"expect_cadence"`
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

// TestSharedTable pins all seven decisions against the shared table: the
// transport rows (op "decide"), the planned-exit rows (op "exit_code"), the
// watchdog hard-exit rows (op "hard_exit"), the resolver's evidence-selection
// rows (op "hard_exit_runner"), the action→exit-code rows
// (op "hard_exit_code"), the successor watchdog-feed rows
// (op "successor_feed"), and the ping-cadence rows (op "ping_cadence").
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
			case "successor_feed":
				if tc.ExpectStage == "" {
					t.Fatalf("successor_feed case %q has no stage expectation", tc.Name)
				}
				got := ResolveSuccessorFeedStage(tc.SuccessorPending, tc.WatchdogEnabled, tc.Authoritative)
				if string(got) != tc.ExpectStage {
					t.Fatalf("ResolveSuccessorFeedStage(pending=%t, watchdog=%t, authoritative=%t) = %q, want %q",
						tc.SuccessorPending, tc.WatchdogEnabled, tc.Authoritative, got, tc.ExpectStage)
				}
			case "ping_cadence":
				if tc.ExpectCadence == 0 {
					t.Fatalf("ping_cadence case %q has no cadence expectation", tc.Name)
				}
				if got := PingCadenceSeconds(tc.IntervalSeconds); got != tc.ExpectCadence {
					t.Fatalf("PingCadenceSeconds(%g) = %g, want %g",
						tc.IntervalSeconds, got, tc.ExpectCadence)
				}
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
	{identity: "dead", newerLive: true, managed: true, handoverDone: false, want: HardExitOverlap,
		why: "newer generation lives: a unit restart would start a duplicate beside it"},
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
	{identity: "none", newerLive: true, managed: true, handoverDone: false, want: HardExitOverlap,
		why: "no own successor but a newer generation lives: refuse the restart exit"},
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
		"stopping_notify": false, "successor_feed": false, "ping_cadence": false,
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

// successorFeedStage names one cell of the successor-feed space: whether the
// boot is an adopted-but-pending overlap successor, whether the unit
// watchdog is configured at all, and whether authority has been claimed.
type successorFeedStage struct {
	pending       bool
	watchdog      bool
	authoritative bool
	want          SuccessorFeedStage
	why           string
}

// successorFeedSpace is the complete 2x2x2 input space of
// ResolveSuccessorFeedStage, one named cell per row: every combination the
// runtime can present is pinned, so a refactor cannot silently drop the
// pending-successor feed or widen it into a readiness report.
var successorFeedSpace = []successorFeedStage{
	{pending: true, watchdog: true, authoritative: false, want: FeedBeforeAuthority,
		why: "the incident cell: adopted as MainPID, claim pending — the feed must start before the boot's long work"},
	{pending: true, watchdog: true, authoritative: true, want: FeedAtAuthority,
		why: "authority claimed: the running-gated start owns feed and readiness"},
	{pending: false, watchdog: true, authoritative: false, want: FeedAtAuthority,
		why: "normal boot: no adoption gap, so no early feed"},
	{pending: false, watchdog: true, authoritative: true, want: FeedAtAuthority,
		why: "a non-pending boot is authoritative by construction; the running-gated start owns it"},
	{pending: true, watchdog: false, authoritative: false, want: FeedNever,
		why: "no watchdog configured: feeding would be a fabricated datagram"},
	{pending: true, watchdog: false, authoritative: true, want: FeedNever,
		why: "watchdog disabled outranks everything"},
	{pending: false, watchdog: false, authoritative: false, want: FeedNever,
		why: "watchdog disabled on a normal boot"},
	{pending: false, watchdog: false, authoritative: true, want: FeedNever,
		why: "watchdog disabled, authoritative"},
}

// TestSuccessorFeedFullSpace pins every cell of the feed decision space.
func TestSuccessorFeedFullSpace(t *testing.T) {
	for _, row := range successorFeedSpace {
		got := ResolveSuccessorFeedStage(row.pending, row.watchdog, row.authoritative)
		if got != row.want {
			t.Fatalf("ResolveSuccessorFeedStage(pending=%t, watchdog=%t, authoritative=%t) = %s, want %s (%s)",
				row.pending, row.watchdog, row.authoritative, got, row.want, row.why)
		}
	}
}

// TestSuccessorFeedAdoptedPendingFeedsBeforeAuthority is the incident stated
// directly: a pending successor with the watchdog enabled must answer
// "before_authority" — the claim poll, MCP discovery and adapter starts may
// all outlast what remains of WatchdogSec, so waiting for the claim is a
// watchdog kill mid-boot.
func TestSuccessorFeedAdoptedPendingFeedsBeforeAuthority(t *testing.T) {
	if got := ResolveSuccessorFeedStage(true, true, false); got != FeedBeforeAuthority {
		t.Fatalf("pending successor with watchdog enabled feeds at %s, want %s", got, FeedBeforeAuthority)
	}
}

// TestSuccessorFeedNeverFabricatesReadiness pins the stage vocabulary
// itself: the pending answer differs from the authoritative one, because the
// early feed carries WATCHDOG=1 only — readiness (READY=1) stays with the
// running-gated start at the claim. If the two stages ever collapsed into
// one, a pending boot would either stay silent again or report readiness it
// does not have.
func TestSuccessorFeedNeverFabricatesReadiness(t *testing.T) {
	if ResolveSuccessorFeedStage(true, true, false) == ResolveSuccessorFeedStage(true, true, true) {
		t.Fatal("pending and authoritative boots must resolve to different feed stages")
	}
}

// TestSuccessorFeedSharedTableCoversEveryOutcome guards the parity rows the
// same way the hard-exit rows are guarded: all three stages must appear in
// the shared table, so no answer of the twin can lose its Python parity pin
// by rows being dropped.
func TestSuccessorFeedSharedTableCoversEveryOutcome(t *testing.T) {
	seen := map[SuccessorFeedStage]bool{}
	for _, tc := range loadSharedCases(t) {
		if tc.Op != "successor_feed" {
			continue
		}
		if tc.ExpectStage == "" {
			t.Fatalf("successor_feed case %q has no stage expectation", tc.Name)
		}
		seen[SuccessorFeedStage(tc.ExpectStage)] = true
	}
	for _, stage := range []SuccessorFeedStage{FeedNever, FeedBeforeAuthority, FeedAtAuthority} {
		if !seen[stage] {
			t.Fatalf("shared table successor_feed rows must cover %q", stage)
		}
	}
}

// pingCadenceRow is one named cell of the cadence space: a WatchdogSec
// interval and the ping cadence the feed loop must run at.
type pingCadenceRow struct {
	interval float64
	want     float64
	why      string
}

// pingCadenceSpace covers the cadence rule end to end: the real unit
// budgets (the 90s incident unit, small units, multi-minute units), the
// floor boundary where half the budget stops being a real sleep, and the
// sub-floor degenerate intervals.
var pingCadenceSpace = []pingCadenceRow{
	{interval: 90, want: 45,
		why: "the incident unit: WatchdogSec 90s pings every 45s"},
	{interval: 10, want: 5,
		why: "a small unit still spends only half its budget between pings"},
	{interval: 300, want: 150,
		why: "a multi-minute unit keeps the half-budget rule at scale"},
	{interval: 120, want: 60,
		why: "two-minute unit"},
	{interval: 2, want: 1,
		why: "sub-second slack, integer case"},
	{interval: 0.02, want: 0.01,
		why: "floor boundary: half the budget is exactly the floor"},
	{interval: 0.01, want: 0.01,
		why: "degenerate interval: half alone would be 5ms, still a real sleep at the floor"},
	{interval: 0.004, want: 0.01,
		why: "sub-floor interval: the floor wins so the loop never busy-spins"},
}

// TestPingCadenceFullSpace pins every cell of the cadence rule.
func TestPingCadenceFullSpace(t *testing.T) {
	for _, row := range pingCadenceSpace {
		if got := PingCadenceSeconds(row.interval); got != row.want {
			t.Fatalf("PingCadenceSeconds(%g) = %g, want %g (%s)",
				row.interval, got, row.want, row.why)
		}
	}
}

// TestPingCadenceSpendsAtMostHalfTheBudget pins the budget side of the
// rule: the cadence must never exceed half the interval, because pinging
// later than that leaves zero slack for an event-loop stall before systemd
// fires — and never drop to zero, because pinging every loop tick would
// busy-loop.
func TestPingCadenceSpendsAtMostHalfTheBudget(t *testing.T) {
	for _, interval := range []float64{90, 45, 10, 2, 0.5, 0.02} {
		got := PingCadenceSeconds(interval)
		if got <= 0 || got > interval/2 {
			t.Fatalf("PingCadenceSeconds(%g) = %g: must be in (0, %g]",
				interval, got, interval/2)
		}
	}
}

// TestPingCadenceFloorIsStable pins the floor's monotonicity: once the
// interval drops below the floor, the cadence stops shrinking — a loop that
// slept proportionally on a near-zero WatchdogUsec would busy-spin the
// event loop to the exclusion of real work.
func TestPingCadenceFloorIsStable(t *testing.T) {
	baseline := PingCadenceSeconds(0.001)
	for _, interval := range []float64{0.002, 0.0005, 0.0001} {
		if got := PingCadenceSeconds(interval); got != baseline {
			t.Fatalf("PingCadenceSeconds(%g) = %g: below the floor the cadence must stay at %g",
				interval, got, baseline)
		}
	}
}

// TestSuccessorFeedSharedTableMirrorsFullSpace ties the shared table to the
// full input space: every cell of the 2x2x2 space must appear in the table
// with the answer this twin computes, so the Python parity pin cannot drift
// from the decision for any combination the runtime can present.
func TestSuccessorFeedSharedTableMirrorsFullSpace(t *testing.T) {
	byCell := map[string]bool{}
	for _, tc := range loadSharedCases(t) {
		if tc.Op != "successor_feed" {
			continue
		}
		if tc.ExpectStage == "" {
			t.Fatalf("successor_feed case %q has no stage expectation", tc.Name)
		}
		byCell[cellKey(tc.SuccessorPending, tc.WatchdogEnabled, tc.Authoritative)] = true
	}
	for _, row := range successorFeedSpace {
		want := ResolveSuccessorFeedStage(row.pending, row.watchdog, row.authoritative)
		key := cellKey(row.pending, row.watchdog, row.authoritative)
		if !byCell[key] {
			t.Fatalf("shared table has no successor_feed row for pending=%t watchdog=%t authoritative=%t (want %s — %s)",
				row.pending, row.watchdog, row.authoritative, want, row.why)
		}
	}
}

func cellKey(pending, watchdog, authoritative bool) string {
	return fmt.Sprintf("%t/%t/%t", pending, watchdog, authoritative)
}

// TestSharedTableCoversEveryPingCadenceClass guards the cadence rows the
// same way the hard-exit rows are guarded: a real unit budget (the 90s
// incident unit and smaller ones) and the floor class (at and below the
// degenerate boundary) must each carry rows, so no input class of the
// cadence rule can lose its Python parity pin by rows being dropped.
func TestSharedTableCoversEveryPingCadenceClass(t *testing.T) {
	classes := map[string]bool{"unit": false, "floor": false}
	for _, tc := range loadSharedCases(t) {
		if tc.Op != "ping_cadence" {
			continue
		}
		if tc.ExpectCadence == 0 {
			t.Fatalf("ping_cadence case %q has no cadence expectation", tc.Name)
		}
		if tc.IntervalSeconds >= 1 {
			classes["unit"] = true
		} else {
			classes["floor"] = true
		}
	}
	for class, seen := range classes {
		if !seen {
			t.Fatalf("shared table ping_cadence rows must cover the %q class", class)
		}
	}
}
