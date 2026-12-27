// Command restartplan is the executable form of the canonical Go twin: it
// reads one request as JSON on stdin and writes the decision as JSON to
// stdout.
//
// This is the bridge the Python tree executes: the contract test in
// tests/gateway/test_restart_plan_contract.py pipes every shared-table
// record (testdata/restart_cases.json) through this binary and asserts
// gateway/restart.py's restart_transport_plan decides identically, so the
// Python function — the one the runtime uses — is pinned against the
// RUNNING Go implementation, not merely against the table. Production
// gateways never shell out to it: deployments (pip, docker) carry no Go
// toolchain, the same reason every other internal/* twin is executed by
// tests rather than at runtime.
//
// Request shapes (one JSON object, "op" selects; "" means "decide"):
//
//	{"op": "decide", "trigger": "user" | "update_signal",
//	 "supervised": bool, "container": bool}
//	  → prints the transport plan.
//
//	{"op": "exit_code", "restart_requested": bool, "via_service": bool,
//	 "successor_started": bool, "supervised": bool,
//	 "newer_live_generation": bool}
//	  → prints the planned exit code as {"code": N, "special": bool}.
//	  With "probe_failed": true the newer-generation probe raised instead
//	  of answering (newer_live_generation is ignored); when no started
//	  successor decides the exit, that is an error → exit 3.
//
//	{"op": "hard_exit", "successor_identity": "live" | "dead" | "unknown" | "none",
//	 "newer_live_generation": bool, "systemd_managed": bool,
//	 "mainpid_handover_done": bool}
//	  → prints the backstop's action as {"action": "requested" | "overlap" | "park"}.
//	  This is the watchdog-exit decision (ResolveHardExitAction): what a
//	  hard-exit backstop on a draining predecessor must do so it can never
//	  kill a live overlap successor's cgroup.
//
//	{"op": "hard_exit_runner", "successor_started": bool,
//	 "successor_identity": "live" | "dead" | "unknown" | "none",
//	 "newer_live_generation": bool, "systemd_managed": bool,
//	 "mainpid_transfer_succeeds": bool}
//	  → prints the resolver's action as {"action": ...}. This is the
//	  evidence-selection layer (ResolveRunnerHardExit): which successor
//	  evidence a draining runner's resolver may let decide — the mirror
//	  only for a dead or absent successor, the runner's own successor
//	  state (plus the MAINPID transfer outcome) otherwise.
//
//	{"op": "hard_exit_code", "action": "requested" | "overlap" | "park",
//	 "armed_exit_code": int}
//	  → prints the code a firing backstop exits with as
//	  {"code": N, "exited": bool}; exited=false is PARK (the backstop must
//	  not exit — HardExitCode).
//
//	{"op": "stopping_notify", "successor_identity": "live" | "dead" | "unknown" | "none",
//	 "newer_live_generation": bool, "systemd_managed": bool,
//	 "mainpid_handover_done": bool}
//	  → prints {"notify": bool}: may THIS draining predecessor emit sd_notify
//	  STOPPING=1 while it is still MAINPID (NotifyStoppingOnAction)? The
//	  managed/handover bits mirror the hard_exit request shape; they never
//	  change the answer — both of their outcomes stay silent.
//
//	{"op": "delegation_block", "status": string, "external": bool,
//	 "age_seconds": float}
//	  → prints {"blocks": bool}: may ONE async-delegation record in this
//	  status pin a gateway restart (DelegationBlocksRestart)? Live statuses
//	  (running/stalling/finalizing) block unless the record is external —
//	  externally-driven records (a mission waiting on a human, an inline
//	  wait) have no runner in this process and never pin it. age_seconds is
//	  how long a finalizing record has been finalizing (absent: just now);
//	  it stops blocking at the completion-hold bound.
//
//	{"op": "completion_hold", "age_seconds": float, "max_seconds": float}
//	  → prints {"live": bool}: does a completion-delivery hold of this age
//	  still pin a restart (CompletionHoldLive)? The bound lets an
//	  undeliverable completion age out instead of holding the process
//	  forever; its durable row stays pending for a running gateway.
//
//	{"op": "accepted_result",
//	 "turn": "success" | "failure" | "cancelled" | "deferred",
//	 "event_ended": bool}
//	  → prints {"settlement": "delivered" | "returned", "releases_hold": bool}:
//	  what the ledger records for a background result an adapter accepted,
//	  given what became of its turn (SettleAcceptedResult), and whether a
//	  restart may stop waiting for it (OutcomeReleasesHold). event_ended
//	  says that the end of the event's processing reports the turn, which
//	  proves no delivery.
//
//	{"op": "take_back", "returns": int, "owner_alive": bool,
//	 "claim_age_seconds": float | null, "idle_seconds": float}
//	  → prints {"take": bool}: may a running gateway queue this pending
//	  result, or does another process still have it (MayTakeBack)?
//	  claim_age_seconds is absent for a row that nobody claimed.
//
//	{"op": "retry_pause", "refusals": int}
//	  → prints {"pause_seconds": float}: how long a result refused this often
//	  waits before it is offered again (RetryPause).
//
//	{"op": "hold_trace", "steps": [{"at": float, "event": "published" |
//	 "accepted" | "waiting" | "delivered" | "dropped" | "returned" | "retry" |
//	 "deferred" | "takeover_lost"}]}
//	  → prints {"holds": [bool]}: whether one result still holds a restart
//	  after each step of its life (TraceHold). An unknown event exits 2.
//
//	{"op": "hand_over", "results": int, "rows": int}
//	  → prints {"route": "ledger" | "hub"}: how a draining gateway gives away a
//	  batch of finished results of which rows are stored (ResolveHandOver).
//
//	{"op": "stopping_ping", ...the stopping_notify inputs...}
//	  → prints {"keep_pinging": bool}: must the stopping gateway keep sending
//	  systemd WATCHDOG=1 until the stop has finished (KeepPingingOnAction)?
//
//	{"op": "held_adapter", "restart_requested": bool, "draining": bool,
//	 "shutting_down": bool,
//	 "connect_state": "not_started" | "finished" | "interrupted"}
//	  → prints {"action": "connect" | "hold" | "drop", "publish": bool,
//	  "tear_down": bool, "hold_again": bool}: may held-back adapters connect
//	  now (ResolveHeldAdapterAction), and what becomes of one whose connect
//	  got as far as connect_state (SettleHeldAdapter)?
//
//	{"op": "adapter_start", "hub_capable": bool, "claim_pending": bool,
//	 "launched_as_successor": bool, "running": bool}
//	  → prints {"hold": bool}: does an adapter wait for the handover instead
//	  of connecting now (HoldAdapterAtStart)?
//
//	{"op": "failed_connect", "adapter_retryable": bool, "lock_conflict": bool,
//	 "after_handover": bool}
//	  → prints {"retry": bool}: is an adapter whose first connect failed
//	  queued for reconnect, or parked (RetryFailedConnect)?
//
//	{"op": "mainpid_datagram", "successor_pid": int, "watchdog_enabled": bool}
//	  → prints {"datagram": string}: the notification that hands MAINPID to
//	  the successor (HandoverDatagram).
//
//	{"op": "feed_start", "watchdog_enabled": bool, "launched_as_successor": bool}
//	  → prints {"start": "never" | "boot" | "running"}: the boot milestone at
//	  which this gateway starts its WATCHDOG=1 pings (ResolveFeedStart).
//
//	{"op": "watchdog_tick", "interval_seconds": float, "lag_seconds": float,
//	 "booting": bool}
//	  → prints {"cadence_seconds": float, "ping": bool}: the time between two
//	  pings (PingCadence), and whether one that is lag_seconds late is still
//	  sent (PingOnTick).
//
//	{"op": "planned_exit_pass", "successor_identity": "live" | "dead" |
//	 "unknown" (else treated as unknown), "successor_pid": int,
//	 "systemd_managed": bool, "mainpid_transfer_succeeds": bool,
//	 "watchdog_enabled": bool}
//	  → prints {"datagrams": [string]}: what one attempt of the predecessor's
//	  planned exit sends to systemd (PlannedExitPass).
//
// An unknown op or trigger exits 2 with a message on stderr.
package main

import (
	"encoding/json"
	"fmt"
	"os"
	"time"

	"github.com/QuixThe2nd/hermes-ide/internal/restartplan"
)

func main() {
	var request struct {
		Op                      string `json:"op"`
		Trigger                 string `json:"trigger"`
		Supervised              bool   `json:"supervised"`
		Container               bool   `json:"container"`
		RestartRequested        bool   `json:"restart_requested"`
		ViaService              bool   `json:"via_service"`
		SuccessorStarted        bool   `json:"successor_started"`
		NewerLiveGeneration     bool   `json:"newer_live_generation"`
		ProbeFailed             bool   `json:"probe_failed"`
		SuccessorIdentity       string `json:"successor_identity"`
		SystemdManaged          bool   `json:"systemd_managed"`
		MainpidHandoverDone     bool   `json:"mainpid_handover_done"`
		MainpidTransferSucceeds bool   `json:"mainpid_transfer_succeeds"`
		Action                  string `json:"action"`
		ArmedExitCode           int    `json:"armed_exit_code"`
		Draining                bool   `json:"draining"`
		ShuttingDown            bool   `json:"shutting_down"`
		ConnectState            string `json:"connect_state"`

		HubCapable       bool `json:"hub_capable"`
		ClaimPending     bool `json:"claim_pending"`
		Running          bool `json:"running"`
		AdapterRetryable bool `json:"adapter_retryable"`
		LockConflict     bool `json:"lock_conflict"`
		AfterHandover    bool `json:"after_handover"`

		SuccessorPID        int     `json:"successor_pid"`
		WatchdogEnabled     bool    `json:"watchdog_enabled"`
		LaunchedAsSuccessor bool    `json:"launched_as_successor"`
		IntervalSeconds     float64 `json:"interval_seconds"`
		LagSeconds          float64 `json:"lag_seconds"`
		Booting             bool    `json:"booting"`

		Returns         int      `json:"returns"`
		OwnerAlive      bool     `json:"owner_alive"`
		ClaimAgeSeconds *float64 `json:"claim_age_seconds"`
		IdleSeconds     float64  `json:"idle_seconds"`
		Refusals        int      `json:"refusals"`

		Steps []restartplan.HoldStep `json:"steps"`

		Results int `json:"results"`
		Rows    int `json:"rows"`

		Status     string  `json:"status"`
		External   bool    `json:"external"`
		AgeSeconds float64 `json:"age_seconds"`
		MaxSeconds float64 `json:"max_seconds"`
		Turn       string  `json:"turn"`
		EventEnded bool    `json:"event_ended"`
	}
	if err := json.NewDecoder(os.Stdin).Decode(&request); err != nil {
		fmt.Fprintf(os.Stderr, "restartplan: unreadable request: %v\n", err)
		os.Exit(2)
	}
	switch op := request.Op; op {
	case "", "decide":
		trigger, err := restartplan.ParseTrigger(request.Trigger)
		if err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(2)
		}
		plan, err := restartplan.Decide(trigger, request.Supervised, request.Container)
		if err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(2)
		}
		emit(plan)
	case "exit_code":
		if request.ProbeFailed {
			code, err := restartplan.ResolveExitCodeProbeFailed(
				request.RestartRequested, request.ViaService,
				request.SuccessorStarted, request.Supervised,
			)
			if err != nil {
				fmt.Fprintln(os.Stderr, err)
				os.Exit(3)
			}
			emit(code)
			return
		}
		emit(restartplan.ResolveExitCode(
			request.RestartRequested, request.ViaService,
			request.SuccessorStarted, request.Supervised,
			request.NewerLiveGeneration,
		))
	case "hard_exit":
		emit(struct {
			Action restartplan.HardExitAction `json:"action"`
		}{restartplan.ResolveHardExitAction(
			request.SuccessorIdentity, request.NewerLiveGeneration,
			request.SystemdManaged, request.MainpidHandoverDone,
		)})
	case "hard_exit_runner":
		emit(struct {
			Action restartplan.HardExitAction `json:"action"`
		}{restartplan.ResolveRunnerHardExit(
			request.SuccessorStarted, request.SuccessorIdentity,
			request.NewerLiveGeneration, request.SystemdManaged,
			request.MainpidTransferSucceeds,
		)})
	case "hard_exit_code":
		code, exited := restartplan.HardExitCode(
			restartplan.HardExitAction(request.Action), request.ArmedExitCode)
		emit(struct {
			Code   int  `json:"code"`
			Exited bool `json:"exited"`
		}{code, exited})
	case "stopping_notify":
		emit(struct {
			Notify bool `json:"notify"`
		}{restartplan.NotifyStoppingOnAction(
			restartplan.ResolveHardExitAction(
				request.SuccessorIdentity, request.NewerLiveGeneration,
				request.SystemdManaged, request.MainpidHandoverDone,
			))})
	case "delegation_block":
		emit(struct {
			Blocks bool `json:"blocks"`
		}{restartplan.DelegationBlocksRestart(request.Status, request.External, request.AgeSeconds)})
	case "completion_hold":
		emit(struct {
			Live bool `json:"live"`
		}{restartplan.CompletionHoldLive(request.AgeSeconds, request.MaxSeconds)})
	case "accepted_result":
		settlement := restartplan.SettleAcceptedResult(
			restartplan.TurnOutcome(request.Turn), request.EventEnded)
		emit(struct {
			Settlement   restartplan.DeliveryOutcome `json:"settlement"`
			ReleasesHold bool                        `json:"releases_hold"`
		}{settlement, restartplan.OutcomeReleasesHold(settlement)})
	case "take_back":
		emit(struct {
			Take bool `json:"take"`
		}{restartplan.MayTakeBack(restartplan.PendingResult{
			Returns:         request.Returns,
			OwnerAlive:      request.OwnerAlive,
			ClaimAgeSeconds: request.ClaimAgeSeconds,
			IdleSeconds:     request.IdleSeconds,
		})})
	case "retry_pause":
		emit(struct {
			PauseSeconds float64 `json:"pause_seconds"`
		}{restartplan.RetryPause(request.Refusals)})
	case "hold_trace":
		holds, err := restartplan.TraceHold(request.Steps)
		if err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(2)
		}
		emit(struct {
			Holds []bool `json:"holds"`
		}{holds})
	case "hand_over":
		emit(struct {
			Route restartplan.HandOverRoute `json:"route"`
		}{restartplan.ResolveHandOver(request.Results, request.Rows)})
	case "stopping_ping":
		emit(struct {
			KeepPinging bool `json:"keep_pinging"`
		}{restartplan.KeepPingingOnAction(
			restartplan.ResolveHardExitAction(
				request.SuccessorIdentity, request.NewerLiveGeneration,
				request.SystemdManaged, request.MainpidHandoverDone,
			))})
	case "held_adapter":
		action := restartplan.ResolveHeldAdapterAction(
			request.RestartRequested, request.Draining, request.ShuttingDown)
		emit(struct {
			Action restartplan.HeldAdapterAction `json:"action"`
			restartplan.HeldAdapterSettlement
		}{action, restartplan.SettleHeldAdapter(
			action, restartplan.HeldConnectState(request.ConnectState))})
	case "adapter_start":
		emit(struct {
			Hold bool `json:"hold"`
		}{restartplan.HoldAdapterAtStart(
			request.HubCapable, request.ClaimPending,
			request.LaunchedAsSuccessor, request.Running)})
	case "failed_connect":
		emit(struct {
			Retry bool `json:"retry"`
		}{restartplan.RetryFailedConnect(
			request.AdapterRetryable, request.LockConflict, request.AfterHandover)})
	case "mainpid_datagram":
		emit(struct {
			Datagram string `json:"datagram"`
		}{restartplan.HandoverDatagram(request.SuccessorPID, request.WatchdogEnabled)})
	case "feed_start":
		emit(struct {
			Start restartplan.FeedStart `json:"start"`
		}{restartplan.ResolveFeedStart(request.WatchdogEnabled, request.LaunchedAsSuccessor)})
	case "watchdog_tick":
		interval := seconds(request.IntervalSeconds)
		emit(struct {
			CadenceSeconds float64 `json:"cadence_seconds"`
			Ping           bool    `json:"ping"`
		}{
			restartplan.PingCadence(interval).Seconds(),
			restartplan.PingOnTick(interval, seconds(request.LagSeconds), request.Booting),
		})
	case "planned_exit_pass":
		emit(struct {
			Datagrams []string `json:"datagrams"`
		}{restartplan.PlannedExitPass{
			Identity:           restartplan.SuccessorIdentity(request.SuccessorIdentity),
			SuccessorPID:       request.SuccessorPID,
			SystemdManaged:     request.SystemdManaged,
			TransferSucceeds:   request.MainpidTransferSucceeds,
			WatchdogConfigured: request.WatchdogEnabled,
		}.Datagrams()})
	default:
		fmt.Fprintf(os.Stderr, "restartplan: unknown op %q\n", op)
		os.Exit(2)
	}
}

func seconds(value float64) time.Duration {
	return time.Duration(value * float64(time.Second))
}

func emit(value any) {
	encoded, err := json.Marshal(value)
	if err != nil {
		fmt.Fprintf(os.Stderr, "restartplan: encode decision: %v\n", err)
		os.Exit(2)
	}
	fmt.Println(string(encoded))
}
