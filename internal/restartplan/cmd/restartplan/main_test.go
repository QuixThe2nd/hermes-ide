package main

import (
	"encoding/json"
	"errors"
	"os/exec"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
)

// buildBinary compiles cmd/restartplan once per test binary so the wire
// contract is exercised against the real executable the Python contract
// test (tests/gateway/test_restart_plan_contract.py) drives.
func buildBinary(t *testing.T) string {
	t.Helper()
	if _, err := exec.LookPath("go"); err != nil {
		t.Skip("no Go toolchain available")
	}
	bin := filepath.Join(t.TempDir(), "restartplan")
	build := exec.Command("go", "build", "-o", bin, ".")
	if out, err := build.CombinedOutput(); err != nil {
		t.Fatalf("build: %v\n%s", err, out)
	}
	return bin
}

// TestBinaryWireContract pins the wire surface: one JSON request on stdin,
// one JSON decision on stdout, exit 2 with a stderr message on a malformed
// request. Success rows decode the answer (key order and whitespace must
// not matter); failure rows match the message class.
func TestBinaryWireContract(t *testing.T) {
	bin := buildBinary(t)
	requests := []struct {
		name    string
		stdin   string
		exit    int
		wantOut string
		wantErr string
	}{
		{
			name:    "decide_manual_host",
			stdin:   `{"op":"decide","trigger":"user","supervised":false,"container":false}`,
			exit:    0,
			wantOut: `{"via_service":false,"detached":true,"spawns_successor":true}`,
		},
		{
			name:    "decide_defaults_when_op_omitted",
			stdin:   `{"trigger":"update_signal","supervised":true,"container":false}`,
			exit:    0,
			wantOut: `{"via_service":true,"detached":false,"spawns_successor":true}`,
		},
		{
			name:    "exit_code_service_restart",
			stdin:   `{"op":"exit_code","restart_requested":true,"via_service":true,"successor_started":false,"supervised":true}`,
			exit:    0,
			wantOut: `{"code":75,"special":true}`,
		},
		{
			name:    "exit_code_clean_exit",
			stdin:   `{"op":"exit_code","restart_requested":true,"via_service":false,"successor_started":false,"supervised":false}`,
			exit:    0,
			wantOut: `{"code":0,"special":false}`,
		},
		{
			name:    "exit_code_newer_generation_owns_the_line",
			stdin:   `{"op":"exit_code","restart_requested":true,"via_service":true,"supervised":true,"newer_live_generation":true}`,
			exit:    0,
			wantOut: `{"code":76,"special":true}`,
		},
		{
			name:    "exit_code_failed_probe_cannot_change_a_started_handover",
			stdin:   `{"op":"exit_code","restart_requested":true,"via_service":true,"successor_started":true,"supervised":true,"probe_failed":true}`,
			exit:    0,
			wantOut: `{"code":76,"special":true}`,
		},
		{
			name:    "exit_code_failed_probe_cannot_change_an_ordinary_stop",
			stdin:   `{"op":"exit_code","via_service":true,"supervised":true,"probe_failed":true}`,
			exit:    0,
			wantOut: `{"code":0,"special":false}`,
		},
		{
			name:    "unknown_op",
			stdin:   `{"op":"drain","trigger":"user"}`,
			exit:    2,
			wantErr: `unknown op "drain"`,
		},
		{
			name:    "unknown_trigger",
			stdin:   `{"trigger":"cron","supervised":false,"container":false}`,
			exit:    2,
			wantErr: "unknown trigger",
		},
		{
			name:    "unreadable_request",
			stdin:   `not json`,
			exit:    2,
			wantErr: "unreadable request",
		},
	}
	for _, tc := range requests {
		t.Run(tc.name, func(t *testing.T) {
			cmd := exec.Command(bin)
			cmd.Stdin = strings.NewReader(tc.stdin)
			out, err := cmd.Output()
			stderr := ""
			if exitErr, ok := err.(*exec.ExitError); ok {
				stderr = string(exitErr.Stderr)
			} else if err != nil {
				t.Fatalf("run binary: %v", err)
			}
			if code := cmd.ProcessState.ExitCode(); code != tc.exit {
				t.Fatalf("exit = %d, want %d (stderr %q)", code, tc.exit, stderr)
			}
			if tc.exit != 0 {
				if !strings.Contains(stderr, tc.wantErr) {
					t.Fatalf("stderr %q missing %q", stderr, tc.wantErr)
				}
				return
			}
			var got, want any
			if err := json.Unmarshal(out, &got); err != nil {
				t.Fatalf("stdout %q is not JSON: %v", out, err)
			}
			if err := json.Unmarshal([]byte(tc.wantOut), &want); err != nil {
				t.Fatalf("expected %q is not JSON: %v", tc.wantOut, err)
			}
			if !reflect.DeepEqual(got, want) {
				t.Fatalf("stdout = %v, want %v", got, want)
			}
		})
	}
}

// TestBinaryHardExitWireContract pins the hard_exit op added for the
// 2026-11-20 watchdog incident: the executable form of
// ResolveHardExitAction, the decision every predecessor-teardown backstop
// (shutdown watchdog, loop-liveness watchdog) consults before it may
// os._exit. The rows are the failure modes that decision exists for: an
// armed exit code must never kill a verified live successor, and an
// identity we cannot fingerprint must never be guessed about.
func TestBinaryHardExitWireContract(t *testing.T) {
	bin := buildBinary(t)
	requests := []struct {
		name    string
		stdin   string
		wantOut string
	}{
		{
			name: "live_unmanaged_successor_hands_over",
			stdin: `{"op":"hard_exit","successor_identity":"live",` +
				`"newer_live_generation":false,"systemd_managed":false,` +
				`"mainpid_handover_done":false}`,
			wantOut: `{"action":"overlap"}`,
		},
		{
			name: "live_managed_without_handover_parks",
			stdin: `{"op":"hard_exit","successor_identity":"live",` +
				`"newer_live_generation":false,"systemd_managed":true,` +
				`"mainpid_handover_done":false}`,
			wantOut: `{"action":"park"}`,
		},
		{
			name: "live_managed_after_handover_hands_over",
			stdin: `{"op":"hard_exit","successor_identity":"live",` +
				`"newer_live_generation":false,"systemd_managed":true,` +
				`"mainpid_handover_done":true}`,
			wantOut: `{"action":"overlap"}`,
		},
		{
			name: "unknown_identity_parks_even_with_newer_generation",
			stdin: `{"op":"hard_exit","successor_identity":"unknown",` +
				`"newer_live_generation":true,"systemd_managed":false,` +
				`"mainpid_handover_done":false}`,
			wantOut: `{"action":"park"}`,
		},
		{
			name: "unrecognized_identity_parks",
			stdin: `{"op":"hard_exit","successor_identity":"",` +
				`"newer_live_generation":false,"systemd_managed":false,` +
				`"mainpid_handover_done":false}`,
			wantOut: `{"action":"park"}`,
		},
		{
			name: "dead_successor_allows_serial_replacement",
			stdin: `{"op":"hard_exit","successor_identity":"dead",` +
				`"newer_live_generation":false,"systemd_managed":false,` +
				`"mainpid_handover_done":false}`,
			wantOut: `{"action":"requested"}`,
		},
		{
			name: "dead_successor_newer_live_managed_without_handover_parks",
			stdin: `{"op":"hard_exit","successor_identity":"dead",` +
				`"newer_live_generation":true,"systemd_managed":true,` +
				`"mainpid_handover_done":false}`,
			wantOut: `{"action":"park"}`,
		},
		{
			name: "no_successor_newer_live_managed_after_handover_hands_over",
			stdin: `{"op":"hard_exit","successor_identity":"none",` +
				`"newer_live_generation":true,"systemd_managed":true,` +
				`"mainpid_handover_done":true}`,
			wantOut: `{"action":"overlap"}`,
		},
		{
			name: "dead_successor_but_newer_live_generation_hands_over",
			stdin: `{"op":"hard_exit","successor_identity":"dead",` +
				`"newer_live_generation":true,"systemd_managed":false,` +
				`"mainpid_handover_done":false}`,
			wantOut: `{"action":"overlap"}`,
		},
	}
	for _, tc := range requests {
		t.Run(tc.name, func(t *testing.T) {
			assertJSONOutput(t, bin, tc.stdin, tc.wantOut)
		})
	}
}

// TestBinaryHardExitCodeWireContract pins the hard_exit_code op: how a
// resolved action maps onto the code the backstop exits with. Overlap
// overrides whatever the backstop was armed with (arming happens before
// the drain, when no successor state is known); requested keeps it; park
// answers exited=false — the backstop stays alive and re-plans.
func TestBinaryHardExitCodeWireContract(t *testing.T) {
	bin := buildBinary(t)
	requests := []struct {
		name    string
		stdin   string
		wantOut string
	}{
		{
			name:    "overlap_overrides_the_armed_failure_code",
			stdin:   `{"op":"hard_exit_code","action":"overlap","armed_exit_code":1}`,
			wantOut: `{"code":76,"exited":true}`,
		},
		{
			name:    "overlap_overrides_the_armed_restart_code",
			stdin:   `{"op":"hard_exit_code","action":"overlap","armed_exit_code":75}`,
			wantOut: `{"code":76,"exited":true}`,
		},
		{
			name:    "requested_keeps_the_armed_code",
			stdin:   `{"op":"hard_exit_code","action":"requested","armed_exit_code":1}`,
			wantOut: `{"code":1,"exited":true}`,
		},
		{
			name:    "park_does_not_exit",
			stdin:   `{"op":"hard_exit_code","action":"park","armed_exit_code":75}`,
			wantOut: `{"code":0,"exited":false}`,
		},
	}
	for _, tc := range requests {
		t.Run(tc.name, func(t *testing.T) {
			assertJSONOutput(t, bin, tc.stdin, tc.wantOut)
		})
	}
}

// TestBinaryRunnerHardExitWireContract pins the hard_exit_runner op: the
// evidence-selection rules of the Python runner resolver
// (gateway/overlap_restart.py::resolve_hard_exit_action) — which successor
// evidence may decide a backstop's action, and what is deliberately not
// read. The rows that matter: a successor-less or dead predecessor still
// consults the registry mirror, while a live or unknown successor's own
// state decides alone (the transfer outcome only for a managed live one).
func TestBinaryRunnerHardExitWireContract(t *testing.T) {
	bin := buildBinary(t)
	requests := []struct {
		name    string
		stdin   string
		wantOut string
	}{
		{
			name: "no_successor_mirror_newer_overlaps",
			stdin: `{"op":"hard_exit_runner","successor_started":false,` +
				`"successor_identity":"none","newer_live_generation":true}`,
			wantOut: `{"action":"overlap"}`,
		},
		{
			name: "no_successor_mirror_quiet_requested",
			stdin: `{"op":"hard_exit_runner","successor_started":false,` +
				`"successor_identity":"none"}`,
			wantOut: `{"action":"requested"}`,
		},
		{
			name: "dead_successor_mirror_newer_overlaps",
			stdin: `{"op":"hard_exit_runner","successor_started":true,` +
				`"successor_identity":"dead","newer_live_generation":true}`,
			wantOut: `{"action":"overlap"}`,
		},
		{
			name: "live_unmanaged_ignores_the_mirror",
			stdin: `{"op":"hard_exit_runner","successor_started":true,` +
				`"successor_identity":"live","newer_live_generation":true}`,
			wantOut: `{"action":"overlap"}`,
		},
		{
			name: "live_managed_transfer_lands_overlaps",
			stdin: `{"op":"hard_exit_runner","successor_started":true,` +
				`"successor_identity":"live","systemd_managed":true,` +
				`"mainpid_transfer_succeeds":true}`,
			wantOut: `{"action":"overlap"}`,
		},
		{
			name: "live_managed_transfer_fails_parks",
			stdin: `{"op":"hard_exit_runner","successor_started":true,` +
				`"successor_identity":"live","systemd_managed":true}`,
			wantOut: `{"action":"park"}`,
		},
		{
			name: "no_successor_managed_newer_transfer_lands_overlaps",
			stdin: `{"op":"hard_exit_runner","successor_started":false,` +
				`"successor_identity":"none","newer_live_generation":true,` +
				`"systemd_managed":true,"mainpid_transfer_succeeds":true}`,
			wantOut: `{"action":"overlap"}`,
		},
		{
			name: "no_successor_managed_newer_transfer_fails_parks",
			stdin: `{"op":"hard_exit_runner","successor_started":false,` +
				`"successor_identity":"none","newer_live_generation":true,` +
				`"systemd_managed":true}`,
			wantOut: `{"action":"park"}`,
		},
		{
			name: "dead_successor_managed_newer_transfer_fails_parks",
			stdin: `{"op":"hard_exit_runner","successor_started":true,` +
				`"successor_identity":"dead","newer_live_generation":true,` +
				`"systemd_managed":true}`,
			wantOut: `{"action":"park"}`,
		},
		{
			name: "unknown_managed_mirror_parks",
			stdin: `{"op":"hard_exit_runner","successor_started":true,` +
				`"successor_identity":"unknown","systemd_managed":true,` +
				`"newer_live_generation":true}`,
			wantOut: `{"action":"park"}`,
		},
	}
	for _, tc := range requests {
		t.Run(tc.name, func(t *testing.T) {
			assertJSONOutput(t, bin, tc.stdin, tc.wantOut)
		})
	}
}

// assertJSONOutput runs the binary with one stdin request and requires a
// zero exit whose stdout decodes equal to wantOut (key order and whitespace
// must not matter).
func assertJSONOutput(t *testing.T, bin, stdin, wantOut string) {
	t.Helper()
	cmd := exec.Command(bin)
	cmd.Stdin = strings.NewReader(stdin)
	out, err := cmd.Output()
	if err != nil {
		t.Fatalf("run binary: %v", err)
	}
	var got, want any
	if err := json.Unmarshal(out, &got); err != nil {
		t.Fatalf("stdout %q is not JSON: %v", out, err)
	}
	if err := json.Unmarshal([]byte(wantOut), &want); err != nil {
		t.Fatalf("expected %q is not JSON: %v", wantOut, err)
	}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("stdout = %v, want %v", got, want)
	}
}

// TestBinaryProbeFailedExit3 pins the exit_code op's probe-failure wire:
// when the newer-live-generation probe raised where its answer would
// decide the code, the binary exits 3 (an unanswered question) instead of
// guessing 75 or 76 — the row that keeps a broken probe from arming the
// unit-level restart that kills a live successor's cgroup.
func TestBinaryProbeFailedExit3(t *testing.T) {
	bin := buildBinary(t)
	cmd := exec.Command(bin)
	cmd.Stdin = strings.NewReader(
		`{"op":"exit_code","restart_requested":true,"via_service":true,` +
			`"successor_started":false,"supervised":true,"probe_failed":true}`)
	out, err := cmd.Output()
	stderr := ""
	if exitErr, ok := err.(*exec.ExitError); ok {
		stderr = string(exitErr.Stderr)
	} else if err != nil {
		t.Fatalf("run binary: %v", err)
	}
	if code := cmd.ProcessState.ExitCode(); code != 3 {
		t.Fatalf("exit = %d, want 3 (stdout %q, stderr %q)", code, out, stderr)
	}
	if len(out) > 0 {
		t.Fatalf("a failed probe must not print a decision, got %q", out)
	}
	if !strings.Contains(stderr, "probe") {
		t.Fatalf("stderr %q must name the failed probe", stderr)
	}
}

// TestBinaryStoppingNotifyWireContract pins the stopping_notify op added
// for the 2026-11-21 incident: may a draining predecessor still emit
// sd_notify STOPPING=1 while it is MAINPID? The rows are the failure
// modes that gate exists for — a live successor (managed or not, handover
// done or not) and an unfingerprintable one must keep the unit
// active(running), while a provably dead successor and an ordinary stop
// keep notifying exactly as before.
func TestBinaryStoppingNotifyWireContract(t *testing.T) {
	bin := buildBinary(t)
	requests := []struct {
		name    string
		stdin   string
		wantOut string
	}{
		{
			name: "live_unmanaged_successor_stays_silent",
			stdin: `{"op":"stopping_notify","successor_identity":"live",` +
				`"newer_live_generation":false,"systemd_managed":false,` +
				`"mainpid_handover_done":false}`,
			wantOut: `{"notify":false}`,
		},
		{
			name: "live_managed_after_handover_stays_silent",
			stdin: `{"op":"stopping_notify","successor_identity":"live",` +
				`"newer_live_generation":false,"systemd_managed":true,` +
				`"mainpid_handover_done":true}`,
			wantOut: `{"notify":false}`,
		},
		{
			name: "live_managed_before_handover_stays_silent",
			stdin: `{"op":"stopping_notify","successor_identity":"live",` +
				`"newer_live_generation":false,"systemd_managed":true,` +
				`"mainpid_handover_done":false}`,
			wantOut: `{"notify":false}`,
		},
		{
			name: "unknown_identity_stays_silent",
			stdin: `{"op":"stopping_notify","successor_identity":"unknown",` +
				`"newer_live_generation":false,"systemd_managed":false,` +
				`"mainpid_handover_done":false}`,
			wantOut: `{"notify":false}`,
		},
		{
			name: "unrecognized_identity_stays_silent",
			stdin: `{"op":"stopping_notify","successor_identity":"",` +
				`"newer_live_generation":false,"systemd_managed":false,` +
				`"mainpid_handover_done":false}`,
			wantOut: `{"notify":false}`,
		},
		{
			name: "dead_successor_notifies",
			stdin: `{"op":"stopping_notify","successor_identity":"dead",` +
				`"newer_live_generation":false,"systemd_managed":false,` +
				`"mainpid_handover_done":false}`,
			wantOut: `{"notify":true}`,
		},
		{
			name: "dead_successor_but_newer_generation_stays_silent",
			stdin: `{"op":"stopping_notify","successor_identity":"dead",` +
				`"newer_live_generation":true,"systemd_managed":false,` +
				`"mainpid_handover_done":false}`,
			wantOut: `{"notify":false}`,
		},
		{
			name: "no_successor_ordinary_stop_notifies",
			stdin: `{"op":"stopping_notify","successor_identity":"none",` +
				`"newer_live_generation":false,"systemd_managed":false,` +
				`"mainpid_handover_done":false}`,
			wantOut: `{"notify":true}`,
		},
	}
	for _, tc := range requests {
		t.Run(tc.name, func(t *testing.T) {
			assertJSONOutput(t, bin, tc.stdin, tc.wantOut)
		})
	}
}

// TestBinaryDelegationBlockWireContract pins the delegation_block op: the
// executable form of DelegationBlocksRestart, the per-record decision the
// gateway's restart wait consults before it may stop(). The rows are the
// failure modes that decision exists for: an owned live child must hold
// the restart open, and an externally-driven record (a mission waiting on
// a human, an inline wait) must never pin the process on a person.
func TestBinaryDelegationBlockWireContract(t *testing.T) {
	bin := buildBinary(t)
	for _, tc := range []struct {
		name  string
		stdin string
		want  string
	}{
		{
			"owned running child blocks the restart",
			`{"op": "delegation_block", "status": "running", "external": false}`,
			`{"blocks": true}`,
		},
		{
			"owned stalling child blocks the restart",
			`{"op": "delegation_block", "status": "stalling", "external": false}`,
			`{"blocks": true}`,
		},
		{
			"owned finalizing child blocks the restart",
			`{"op": "delegation_block", "status": "finalizing", "external": false}`,
			`{"blocks": true}`,
		},
		{
			"child stuck finalizing stops blocking at the bound",
			`{"op": "delegation_block", "status": "finalizing", "external": false, "age_seconds": 300}`,
			`{"blocks": false}`,
		},
		{
			"external record never blocks even while live",
			`{"op": "delegation_block", "status": "running", "external": true}`,
			`{"blocks": false}`,
		},
		{
			"terminal record does not block",
			`{"op": "delegation_block", "status": "completed", "external": false}`,
			`{"blocks": false}`,
		},
		{
			"unknown status does not block",
			`{"op": "delegation_block", "status": "unknown_future_status", "external": false}`,
			`{"blocks": false}`,
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			assertJSONOutput(t, bin, tc.stdin, tc.want)
		})
	}
}

// TestBinaryStoppingPingWireContract pins the watchdog-ping answer: pings go
// on exactly when stopping_notify keeps systemd in the dark about the stop.
func TestBinaryStoppingPingWireContract(t *testing.T) {
	bin := buildBinary(t)
	requests := []struct {
		name    string
		stdin   string
		wantOut string
	}{
		{
			name: "live_successor_keeps_pinging",
			stdin: `{"op":"stopping_ping","successor_identity":"live",` +
				`"newer_live_generation":false,"systemd_managed":true,` +
				`"mainpid_handover_done":false}`,
			wantOut: `{"keep_pinging":true}`,
		},
		{
			name: "unrecognized_identity_keeps_pinging",
			stdin: `{"op":"stopping_ping","successor_identity":"",` +
				`"newer_live_generation":false,"systemd_managed":false,` +
				`"mainpid_handover_done":false}`,
			wantOut: `{"keep_pinging":true}`,
		},
		{
			name: "dead_successor_ends_the_pings",
			stdin: `{"op":"stopping_ping","successor_identity":"dead",` +
				`"newer_live_generation":false,"systemd_managed":false,` +
				`"mainpid_handover_done":false}`,
			wantOut: `{"keep_pinging":false}`,
		},
		{
			name: "ordinary_stop_ends_the_pings",
			stdin: `{"op":"stopping_ping","successor_identity":"none",` +
				`"newer_live_generation":false,"systemd_managed":false,` +
				`"mainpid_handover_done":false}`,
			wantOut: `{"keep_pinging":false}`,
		},
	}
	for _, tc := range requests {
		t.Run(tc.name, func(t *testing.T) {
			assertJSONOutput(t, bin, tc.stdin, tc.wantOut)
		})
	}
}

// TestBinaryCompletionHoldWireContract pins the completion_hold op: the
// executable form of CompletionHoldLive, the window a finished-but-
// undelivered completion may hold a restart open. The rows are the
// failure modes that window exists for: a fresh completion (still queued
// or mid-delivery) must keep the restart waiting, and an aged-out hold
// must let it go — the durable row stays pending for a running gateway.
func TestBinaryCompletionHoldWireContract(t *testing.T) {
	bin := buildBinary(t)
	for _, tc := range []struct {
		name  string
		stdin string
		want  string
	}{
		{
			"fresh hold is live",
			`{"op": "completion_hold", "age_seconds": 0, "max_seconds": 300}`,
			`{"live": true}`,
		},
		{
			"mid-window hold is live",
			`{"op": "completion_hold", "age_seconds": 42.5, "max_seconds": 300}`,
			`{"live": true}`,
		},
		{
			"hold at the bound expires",
			`{"op": "completion_hold", "age_seconds": 300, "max_seconds": 300}`,
			`{"live": false}`,
		},
		{
			"hold past the bound expires",
			`{"op": "completion_hold", "age_seconds": 3600, "max_seconds": 300}`,
			`{"live": false}`,
		},
		{
			"negative age expires like the Python twin",
			`{"op": "completion_hold", "age_seconds": -1, "max_seconds": 300}`,
			`{"live": false}`,
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			assertJSONOutput(t, bin, tc.stdin, tc.want)
		})
	}
}

// TestBinaryAcceptedResultWireContract pins the accepted_result op, including
// a request without a turn: a result nobody can account for is returned.
func TestBinaryAcceptedResultWireContract(t *testing.T) {
	bin := buildBinary(t)
	for stdin, want := range map[string]string{
		`{"op": "accepted_result", "turn": "success"}`:                      `{"settlement": "delivered", "releases_hold": true}`,
		`{"op": "accepted_result", "turn": "deferred"}`:                     `{"settlement": "returned", "releases_hold": true}`,
		`{"op": "accepted_result", "turn": "cancelled"}`:                    `{"settlement": "returned", "releases_hold": true}`,
		`{"op": "accepted_result"}`:                                         `{"settlement": "returned", "releases_hold": true}`,
		`{"op": "accepted_result", "turn": "success", "event_ended": true}`: `{"settlement": "returned", "releases_hold": true}`,
	} {
		assertJSONOutput(t, bin, stdin, want)
	}
}

// TestBinaryTakeBackWireContract pins the take_back and retry_pause ops. An
// absent claim age must not read as a claim of age zero, or no returned
// result would ever be taken back.
func TestBinaryTakeBackWireContract(t *testing.T) {
	bin := buildBinary(t)
	for stdin, want := range map[string]string{
		`{"op": "take_back", "returns": 1, "owner_alive": true, "idle_seconds": 1}`:                            `{"take": true}`,
		`{"op": "take_back", "returns": 1, "owner_alive": true, "idle_seconds": 1, "claim_age_seconds": null}`: `{"take": true}`,
		`{"op": "take_back", "returns": 1, "owner_alive": true, "idle_seconds": 1, "claim_age_seconds": 0}`:    `{"take": false}`,
		`{"op": "take_back", "owner_alive": true, "idle_seconds": 3600}`:                                       `{"take": false}`,
		`{"op": "retry_pause", "refusals": 3}`:                                                                 `{"pause_seconds": 4}`,
		`{"op": "retry_pause"}`:                                                                                `{"pause_seconds": 0}`,
	} {
		assertJSONOutput(t, bin, stdin, want)
	}
}

// TestBinaryHoldTraceWireContract pins the hold_trace op. A trace nobody can
// play must fail loudly: an answer for part of it would read as agreement
// between the twins about steps neither of them took.
func TestBinaryHoldTraceWireContract(t *testing.T) {
	bin := buildBinary(t)
	assertJSONOutput(t, bin, `{"op": "hold_trace", "steps": [{"at": 0, "event": "published"},
		{"at": 1, "event": "returned"}, {"at": 299, "event": "accepted"}, {"at": 300, "event": "waiting"}]}`,
		`{"holds": [true, false, true, false]}`)
	assertJSONOutput(t, bin, `{"op": "hold_trace"}`, `{"holds": []}`)

	cmd := exec.Command(bin)
	cmd.Stdin = strings.NewReader(`{"op": "hold_trace", "steps": [{"at": 0, "event": "published"}, {"at": 1}]}`)
	out, err := cmd.Output()
	var exitErr *exec.ExitError
	if !errors.As(err, &exitErr) || exitErr.ExitCode() != 2 || len(out) > 0 {
		t.Fatalf("a step without an event answered %q, %v, want exit 2 and no answer", out, err)
	}
	if !strings.Contains(string(exitErr.Stderr), "unknown hold event") {
		t.Fatalf("stderr = %q does not name the problem", exitErr.Stderr)
	}
}

// TestBinaryHeldAdapterWireContract pins the held-adapter request fields and
// the flat answer object, including the fail-safe for a missing connect state.
func TestBinaryHeldAdapterWireContract(t *testing.T) {
	bin := buildBinary(t)
	requests := []struct {
		name    string
		stdin   string
		wantOut string
	}{
		{
			name: "serving_gateway_publishes",
			stdin: `{"op":"held_adapter","restart_requested":false,"draining":false,` +
				`"shutting_down":false,"connect_state":"finished"}`,
			wantOut: `{"action":"connect","publish":true,"tear_down":false,"hold_again":false}`,
		},
		{
			name: "drain_holds_an_unstarted_adapter",
			stdin: `{"op":"held_adapter","restart_requested":true,"draining":true,` +
				`"shutting_down":false,"connect_state":"not_started"}`,
			wantOut: `{"action":"hold","publish":false,"tear_down":false,"hold_again":true}`,
		},
		{
			name: "drain_tears_down_an_interrupted_connect",
			stdin: `{"op":"held_adapter","restart_requested":true,"draining":true,` +
				`"shutting_down":false,"connect_state":"interrupted"}`,
			wantOut: `{"action":"hold","publish":false,"tear_down":true,"hold_again":true}`,
		},
		{
			name: "shutdown_drops_a_finished_connect",
			stdin: `{"op":"held_adapter","restart_requested":false,"draining":false,` +
				`"shutting_down":true,"connect_state":"finished"}`,
			wantOut: `{"action":"drop","publish":false,"tear_down":true,"hold_again":false}`,
		},
		{
			name:    "missing_connect_state_never_publishes",
			stdin:   `{"op":"held_adapter"}`,
			wantOut: `{"action":"connect","publish":false,"tear_down":true,"hold_again":true}`,
		},
	}
	for _, tc := range requests {
		t.Run(tc.name, func(t *testing.T) {
			assertJSONOutput(t, bin, tc.stdin, tc.wantOut)
		})
	}
}

// TestBinaryDelegationBlockEdgeRows pins the wire surface for the rows a
// hand-typed request can still produce: stalling/finalizing externals, an
// interrupted record, an empty status (a missing "status" key decodes to
// ""), and a missing "external" key (decodes to false — the owned
// interpretation, matching the Python twin's bool(record.get("external"))).
func TestBinaryDelegationBlockEdgeRows(t *testing.T) {
	bin := buildBinary(t)
	for _, tc := range []struct {
		name  string
		stdin string
		want  string
	}{
		{
			"external stalling record never blocks",
			`{"op": "delegation_block", "status": "stalling", "external": true}`,
			`{"blocks": false}`,
		},
		{
			"external finalizing record never blocks",
			`{"op": "delegation_block", "status": "finalizing", "external": true}`,
			`{"blocks": false}`,
		},
		{
			"interrupted record does not block",
			`{"op": "delegation_block", "status": "interrupted", "external": false}`,
			`{"blocks": false}`,
		},
		{
			"missing status key decodes empty and does not block",
			`{"op": "delegation_block", "external": false}`,
			`{"blocks": false}`,
		},
		{
			"missing external key decodes false: an owned live record blocks",
			`{"op": "delegation_block", "status": "running"}`,
			`{"blocks": true}`,
		},
		{
			"running child still blocks past the finalizing bound",
			`{"op": "delegation_block", "status": "running", "age_seconds": 86400}`,
			`{"blocks": true}`,
		},
		{
			"finalizing child stops blocking when the clock moved back",
			`{"op": "delegation_block", "status": "finalizing", "age_seconds": -1}`,
			`{"blocks": false}`,
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			assertJSONOutput(t, bin, tc.stdin, tc.want)
		})
	}
}

// TestBinaryCompletionHoldEdgeRows pins the wire surface at the window's
// edges: the last instant before the bound is live, a zero bound makes
// nothing live (the degenerate window), and fractional ages compare
// exactly — a drift of one representable step at the boundary would let
// the twins disagree about whether a restart may proceed.
func TestBinaryCompletionHoldEdgeRows(t *testing.T) {
	bin := buildBinary(t)
	for _, tc := range []struct {
		name  string
		stdin string
		want  string
	}{
		{
			"last representable instant before the bound is live",
			`{"op": "completion_hold", "age_seconds": 299.999, "max_seconds": 300}`,
			`{"live": true}`,
		},
		{
			"zero bound: nothing is ever live, even age zero",
			`{"op": "completion_hold", "age_seconds": 0, "max_seconds": 0}`,
			`{"live": false}`,
		},
		{
			"tiny custom bound honors the same window rule",
			`{"op": "completion_hold", "age_seconds": 0.25, "max_seconds": 0.5}`,
			`{"live": true}`,
		},
		{
			"tiny custom bound expires at it",
			`{"op": "completion_hold", "age_seconds": 0.5, "max_seconds": 0.5}`,
			`{"live": false}`,
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			assertJSONOutput(t, bin, tc.stdin, tc.want)
		})
	}
}

// TestBinaryWatchdogWireContract pins the request fields and answers of the
// watchdog ops, including what a request without its fields gets.
func TestBinaryWatchdogWireContract(t *testing.T) {
	bin := buildBinary(t)
	requests := []struct {
		name    string
		stdin   string
		wantOut string
	}{
		{
			name:    "handover_pings",
			stdin:   `{"op":"mainpid_datagram","successor_pid":77,"watchdog_enabled":true}`,
			wantOut: `{"datagram":"MAINPID=77\nWATCHDOG=1"}`,
		},
		{
			name:    "handover_without_watchdog",
			stdin:   `{"op":"mainpid_datagram","successor_pid":77}`,
			wantOut: `{"datagram":"MAINPID=77"}`,
		},
		{
			name:    "successor_feeds_at_boot",
			stdin:   `{"op":"feed_start","watchdog_enabled":true,"launched_as_successor":true}`,
			wantOut: `{"start":"boot"}`,
		},
		{
			name:    "unconfigured_watchdog_never_feeds",
			stdin:   `{"op":"feed_start"}`,
			wantOut: `{"start":"never"}`,
		},
		{
			name:    "late_running_tick",
			stdin:   `{"op":"watchdog_tick","interval_seconds":3,"lag_seconds":0.8}`,
			wantOut: `{"cadence_seconds":1.5,"ping":false}`,
		},
		{
			name:    "late_booting_tick",
			stdin:   `{"op":"watchdog_tick","interval_seconds":3,"lag_seconds":0.8,"booting":true}`,
			wantOut: `{"cadence_seconds":1.5,"ping":true}`,
		},
		{
			name: "parked_exit_pings",
			stdin: `{"op":"planned_exit_pass","successor_identity":"unknown",` +
				`"successor_pid":77,"systemd_managed":true,"watchdog_enabled":true}`,
			wantOut: `{"datagrams":["WATCHDOG=1"]}`,
		},
		{
			name:    "silent_exit_answers_a_list",
			stdin:   `{"op":"planned_exit_pass","successor_identity":"dead"}`,
			wantOut: `{"datagrams":[]}`,
		},
		{
			name: "exit_hands_over_to_the_newer_generation",
			stdin: `{"op":"planned_exit_pass","successor_identity":"none",` +
				`"newer_generation_pid":88,"systemd_managed":true,` +
				`"mainpid_transfer_succeeds":true,"watchdog_enabled":true}`,
			wantOut: `{"datagrams":["MAINPID=88\nWATCHDOG=1"]}`,
		},
		{
			name: "unmanaged_exit_leaves_the_newer_generation_alone",
			stdin: `{"op":"planned_exit_pass","successor_identity":"dead",` +
				`"newer_generation_pid":88,"mainpid_transfer_succeeds":true}`,
			wantOut: `{"datagrams":[]}`,
		},
	}
	for _, tc := range requests {
		t.Run(tc.name, func(t *testing.T) {
			assertJSONOutput(t, bin, tc.stdin, tc.wantOut)
		})
	}
}
