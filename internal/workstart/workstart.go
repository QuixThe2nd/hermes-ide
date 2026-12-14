// Package workstart is the canonical contract statement for delegate_*
// work-start delivery-mode resolution.
//
// A model-facing delegate_* work-start call (delegate_agent,
// delegate_claude_agent, the four delegate_<lane> tools, delegate_assistant)
// advertises NO `background` parameter and no delegation.default_background
// override exists: the delivery mode is derived from the session alone. A
// session that can receive a late completion (interactive CLI/TUI/gateway
// turn) DETACHES — the call returns a handle immediately and exactly one
// completion re-enters the conversation later. A finite session with no
// later result consumer (cron job, one-shot run, stateless HTTP endpoint
// with no declared server-history consumer) keeps the safe fallback: the
// work runs inline and the result returns in the same call. Internal Python
// callers keep an explicit background kwarg that is never second-guessed.
//
// This module OWNS the decisions and the user/model-visible strings: the
// Python runtime (tools/async_delegation.py, tools/delegate_lane_tool.py,
// tools/claude_agent_tool.py, plugins/missions/__init__.py) routes every one
// of them through tools/workstart_bridge.py into the cmd/workstart binary
// (see bridge.go for the production surface). The absent-helper posture is
// documented on the bridge: the strict work-start gate fails closed to
// inline, the wide explicit gate fails open, strings degrade to short
// generic refusals.
//
// tests/tools/test_workstart_go_contract.py pins the parity three ways —
// production Python call paths, the bridge surface, and the Go twin's
// shared-table replay (testdata/workstart_cases.json) must produce
// identical transcripts.
//
// Invariants of the contract (each has a test in workstart_test.go and at
// least one case in the shared table):
//
//   - An explicit internal background value wins exactly as written, coerced
//     through the shared truthy set; omitted takes the session-derived mode.
//     No config key participates.
//   - The omitted/work-start gate is STRICTER than the explicit gate: it
//     refuses one-shot chat sessions and stateless HTTP requests without a
//     declared server-history consumer, both of which the explicit gate
//     accepts (explicit fails loudly before work, so it may trust the widest
//     capability test).
//   - An unavailable session context is CAPABLE (the import-failure fallback
//     returns supported) on both gates.
//   - A dispatch rejection never runs the work: the lane wrapper returns an
//     actionable error naming the reason and the retry action; it never
//     blocks the interactive turn on an inline run and never executes the
//     lane (a retry would double-run it).
//   - Every user/model-visible string (unsupported reason, capacity refusal,
//     per-tool rejection wrappers) is owned here so the two implementations
//     cannot drift.
package workstart

import (
	"fmt"
	"strings"
)

// ---------------------------------------------------------------------------
// Truthy coercion — mirrors utils.is_truthy_value(value, default=False).
// ---------------------------------------------------------------------------

// truthyStrings is the project's shared truthy string set (utils.TRUTHY_STRINGS).
var truthyStrings = map[string]bool{"1": true, "true": true, "yes": true, "on": true}

// IsTruthy coerces a JSON-shaped value the way utils.is_truthy_value does
// with default=False: nil is false; strings match the truthy set after
// trim+lowercase; bools are themselves; numbers are truthy when non-zero
// (Python bool(value)); empty arrays/objects are false, non-empty true.
func IsTruthy(value any) bool {
	switch v := value.(type) {
	case nil:
		return false
	case bool:
		return v
	case string:
		return truthyStrings[strings.ToLower(strings.TrimSpace(v))]
	case float64:
		return v != 0
	case int:
		return v != 0
	case []any:
		return len(v) > 0
	case map[string]any:
		return len(v) > 0
	default:
		return false
	}
}

// ---------------------------------------------------------------------------
// Session capability inputs.
// ---------------------------------------------------------------------------

// Session carries the capability facts the resolvers read out of
// gateway.session_context (contextvars on the Python side).
type Session struct {
	// ContextAvailable is false when gateway.session_context cannot be
	// imported at all; BOTH gates then answer "capable" (the Python
	// try/except fallback) rather than wedge the delivery mode.
	ContextAvailable bool `json:"context_available"`
	// AsyncDeliverySupported mirrors session_context.async_delivery_supported():
	// false on cron jobs, one-shot `hermes -z` runs, workers and stateless
	// HTTP endpoints.
	AsyncDeliverySupported bool `json:"async_delivery_supported"`
	// SingleQuerySession mirrors HERMES_SINGLE_QUERY_SESSION=1: a finite
	// one-shot `hermes -q` chat whose process exits after the turn.
	SingleQuerySession bool `json:"single_query_session"`
	// OriginSessionID mirrors async_delegation._current_origin_session_id():
	// the raw session id of an originating api_server request, "" elsewhere.
	OriginSessionID string `json:"origin_session_id"`
	// SessionHistoryDeliveryDeclared mirrors
	// session_context.session_history_delivery_supported(): a stateless HTTP
	// request that DECLARED a server-history consumer for late completions
	// (#98619 — default-deny when undeclared).
	SessionHistoryDeliveryDeclared bool `json:"session_history_delivery_declared"`
}

// InteractiveSession is the common case: a live CLI/TUI/gateway turn.
func InteractiveSession() Session {
	return Session{ContextAvailable: true, AsyncDeliverySupported: true}
}

// ---------------------------------------------------------------------------
// Work-start gate (the strict, omitted-argument test).
// ---------------------------------------------------------------------------

// WorkStartBackground mirrors
// async_delegation._omitted_default_delivery_supported() — the resolver
// behind resolve_work_start_background(). It is deliberately STRICTER than
// DeliverySupported: the omitted default falls back SILENTLY to blocking,
// so a detach is granted only when a consumer genuinely owns a later turn.
func WorkStartBackground(s Session) bool {
	if !s.ContextAvailable {
		// Mirror the import-failure fallback: capable, never wedged.
		return true
	}
	if !s.AsyncDeliverySupported {
		// Stateless channel: only a raw session id WITH a declared
		// server-history consumer can consume a detached result.
		if s.OriginSessionID == "" {
			return false
		}
		return s.SessionHistoryDeliveryDeclared
	}
	if s.SingleQuerySession {
		// `hermes -q` never declares async_delivery=false, but its process
		// exits after the turn: a returned handle would strand the result.
		return false
	}
	return true
}

// ---------------------------------------------------------------------------
// Explicit gate (the wide, fail-loud test).
// ---------------------------------------------------------------------------

// UnsupportedReason is the exact user-facing refusal
// background_delivery_supported() returns for an incapable session. It must
// say that no work was started.
const UnsupportedReason = "background delivery is not available in this " +
	"session: it cannot receive a detached result after the turn ends (a " +
	"one-shot runner such as `hermes -z`, a cron job, or a stateless HTTP " +
	"endpoint). NO WORK WAS STARTED. Run the task in the foreground this " +
	"turn instead."

// DeliverySupported mirrors async_delegation.background_delivery_supported():
// the WIDE capability test an explicit internal background=true is checked
// against. An api_server origin session id is a supported channel even
// without push (gateway.wake self-posts a fresh turn).
func DeliverySupported(s Session) (bool, string) {
	if !s.ContextAvailable {
		return true, ""
	}
	if s.AsyncDeliverySupported {
		return true, ""
	}
	if s.OriginSessionID != "" {
		return true, ""
	}
	return false, UnsupportedReason
}

// ---------------------------------------------------------------------------
// Internal explicit-argument resolution.
// ---------------------------------------------------------------------------

// ResolveInternalBackground mirrors async_delegation.resolve_background_arg():
// an explicit internal value (present and non-nil) is coerced through
// IsTruthy and NEVER second-guessed; an absent value takes the
// session-derived work-start mode. A model-supplied value never reaches
// this function — the model-facing boundary forwards None.
func ResolveInternalBackground(explicit any, hasExplicit bool, s Session) bool {
	if hasExplicit && explicit != nil {
		return IsTruthy(explicit)
	}
	return WorkStartBackground(s)
}

// ---------------------------------------------------------------------------
// Dispatch refusal messages (owned strings).
// ---------------------------------------------------------------------------

// CapacityError mirrors the capacity refusal dispatch_async_delegation
// stamps on a rejected handle when the async pool is full.
func CapacityError(running int) string {
	return fmt.Sprintf(
		"Async delegation capacity reached (%d running). Wait for one to "+
			"finish (its result will re-enter the chat), then retry. Raise "+
			"delegation.max_concurrent_children in config.yaml to allow more "+
			"concurrent background subagents.", running)
}

// defaultPoolReason is the fallback reason when a rejection carries none.
const defaultPoolReason = "the background delegation pool is at capacity"

// LaneRejectionError mirrors tools/delegate_lane_tool._dispatch_lane_background:
// a rejected lane dispatch fails CLEARLY — no work started, no inline
// fallback, no double execution on retry — with an actionable message.
func LaneRejectionError(dispatchError string) string {
	if dispatchError == "" {
		dispatchError = defaultPoolReason
	}
	return "The background dispatch was rejected and NO WORK WAS STARTED: " +
		dispatchError +
		" Wait for a running delegation to finish (its result re-enters the " +
		"chat), then retry the lane call — do not poll or re-run immediately."
}

// ClaudeRejectionError mirrors
// tools/claude_agent_tool._dispatch_claude_background's refusal.
func ClaudeRejectionError(dispatchError string) string {
	if dispatchError == "" {
		dispatchError = defaultPoolReason
	}
	return "The background dispatch was rejected and NO WORK WAS STARTED: " +
		dispatchError +
		" Wait for a running delegation to finish, then retry."
}

// MissionRejectionError mirrors plugins/missions._register_background_mission's
// background_rejected message (the mission was rolled back).
func MissionRejectionError(registrationError string) string {
	if registrationError == "" {
		registrationError = "registration refused"
	}
	return "The background registration was rejected and the mission was " +
		"rolled back — nothing is running and the chat is untouched. Reason: " +
		registrationError +
		". Wait for a running delegation to finish, then retry."
}

// LaneAcceptanceNote is the `note` field the lane acceptance envelope
// carries (delegate_lane_tool._dispatch_lane_background).
const LaneAcceptanceNote = "The lane run is underway in the background. " +
	"The receipt re-enters the conversation as a new message when the run " +
	"finishes. Do not wait or poll — just continue."

// ClaudeAcceptanceNote is the `note` field the Claude Code acceptance
// envelope carries (tools/claude_agent_tool._dispatch_claude_background).
const ClaudeAcceptanceNote = "The Claude Code run is underway in the " +
	"background. You and the user can keep working; its result re-enters " +
	"the conversation as a new message when the run finishes. Do not wait " +
	"or poll — just continue."

// MissionAcceptanceNote is the `note` field the mission acceptance envelope
// carries (plugins/missions.handle_delegate_assistant).
const MissionAcceptanceNote = "The assistant mission is underway in the " +
	"background. You and the user can keep working; the outcome re-enters " +
	"the conversation as a new message when the mission completes or is " +
	"cancelled. Do not wait or poll — just continue."

// BatchCapacityError mirrors
// tools/async_delegation.dispatch_async_delegation_batch's refusal — same
// capacity condition, units wording.
func BatchCapacityError(running int) string {
	return fmt.Sprintf(
		"Async delegation capacity reached (%d running). Wait for one to "+
			"finish (its result will re-enter the chat), or raise "+
			"delegation.max_concurrent_children in config.yaml to allow more "+
			"concurrent background units.", running)
}

// ---------------------------------------------------------------------------
// Lane dispatch outcome.
// ---------------------------------------------------------------------------

// LaneMode names the three ways a delegate_<lane> call can end.
type LaneMode string

const (
	// LaneModeEnvelope: the run detached; the call returned the shared
	// background acceptance envelope immediately.
	LaneModeEnvelope LaneMode = "envelope"
	// LaneModeInline: the finite-session safe fallback — the lane ran on the
	// caller's thread and the receipt returned in the same call.
	LaneModeInline LaneMode = "inline"
	// LaneModeError: the dispatch was rejected; NO work started and the call
	// returned an actionable error.
	LaneModeError LaneMode = "error"
)

// LaneOutcome is the observable result of one delegate_<lane> call.
type LaneOutcome struct {
	Mode LaneMode `json:"mode"`
	// WorkStarted is false ONLY for LaneModeError: a rejected dispatch must
	// leave zero running work behind (the caller's retry would double-run it).
	WorkStarted bool   `json:"work_started"`
	Error       string `json:"error,omitempty"`
}

// DispatchResult is the subset of a dispatch_background_delegation return
// the lane wrapper switches on.
type DispatchResult struct {
	Status string `json:"status"` // "dispatched" | "rejected"
	Error  string `json:"error,omitempty"`
}

// DecideLane mirrors delegate_lane's mode switch: the session-derived
// work-start gate picks detach vs inline; only a detached attempt consults
// the dispatch verdict, and a rejection is an error — never an inline run
// (the finite-session inline fallback is keyed on the SESSION, never on
// pool pressure).
func DecideLane(s Session, dispatch DispatchResult) LaneOutcome {
	if !WorkStartBackground(s) {
		return LaneOutcome{Mode: LaneModeInline, WorkStarted: true}
	}
	if dispatch.Status == "dispatched" {
		return LaneOutcome{Mode: LaneModeEnvelope, WorkStarted: true}
	}
	return LaneOutcome{
		Mode:        LaneModeError,
		WorkStarted: false,
		Error:       LaneRejectionError(dispatch.Error),
	}
}
