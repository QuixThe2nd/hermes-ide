package workstart

import "fmt"

// Production bridge surface: tools/workstart_bridge.py shells out to
// cmd/workstart with these payloads. Replay remains the shared-table twin;
// these request/response types are the runtime contract.

// DecideRequest is the stdin payload of `workstart decide`: the same
// delivery facts Replay consumes, plus the model-explicit background
// argument when one was supplied.
type DecideRequest struct {
	Session     Session     `json:"session"`
	Explicit    interface{} `json:"explicit,omitempty"`
	HasExplicit bool        `json:"has_explicit,omitempty"`
}

// DecideResult is the stdout payload of `workstart decide`.
type DecideResult struct {
	Background        bool   `json:"background"`
	DeliverySupported bool   `json:"delivery_supported"`
	UnsupportedReason string `json:"unsupported_reason,omitempty"`
}

// Decide answers both questions a work-start caller asks about a session:
// does the internal default detach, and does background delivery work here.
func Decide(req DecideRequest) DecideResult {
	supported, reason := DeliverySupported(req.Session)
	return DecideResult{
		Background:        ResolveInternalBackground(req.Explicit, req.HasExplicit, req.Session),
		DeliverySupported: supported,
		UnsupportedReason: reason,
	}
}

// LaneRequest is the stdin payload of `workstart lane_outcome`.
type LaneRequest struct {
	Session  Session        `json:"session"`
	Dispatch DispatchResult `json:"dispatch"`
}

// LaneReply extends LaneOutcome with the acceptance note carried by the
// envelope the model receives when a lane dispatch is admitted.
type LaneReply struct {
	Mode        LaneMode `json:"mode"`
	WorkStarted bool     `json:"work_started"`
	Error       string   `json:"error,omitempty"`
	Note        string   `json:"note,omitempty"`
}

// DecideLaneOutcome maps a registry dispatch outcome to the lane's reply:
// envelope (+ acceptance note) when admitted, actionable error otherwise.
func DecideLaneOutcome(req LaneRequest) LaneReply {
	outcome := DecideLane(req.Session, req.Dispatch)
	reply := LaneReply{
		Mode:        outcome.Mode,
		WorkStarted: outcome.WorkStarted,
		Error:       outcome.Error,
	}
	if outcome.Mode == LaneModeEnvelope {
		reply.Note = LaneAcceptanceNote
	}
	return reply
}

// FormatKind names an owned user/model-visible string.
type FormatKind string

const (
	FormatCapacityError         FormatKind = "capacity_error"
	FormatBatchCapacityError    FormatKind = "batch_capacity_error"
	FormatLaneRejection         FormatKind = "lane_rejection"
	FormatClaudeRejection       FormatKind = "claude_rejection"
	FormatMissionRejection      FormatKind = "mission_rejection"
	FormatAcceptanceNote        FormatKind = "acceptance_note"
	FormatClaudeAcceptanceNote  FormatKind = "claude_acceptance_note"
	FormatMissionAcceptanceNote FormatKind = "mission_acceptance_note"
)

// FormatRequest is the stdin payload of `workstart format`.
type FormatRequest struct {
	Kind    FormatKind `json:"kind"`
	Running int        `json:"running,omitempty"`
	Reason  string     `json:"reason,omitempty"`
}

// Format renders one owned string. An unknown kind is an error: the bridge
// must fall back to its documented degraded posture, never to a guessed text.
func Format(req FormatRequest) (string, error) {
	switch req.Kind {
	case FormatCapacityError:
		return CapacityError(req.Running), nil
	case FormatBatchCapacityError:
		return BatchCapacityError(req.Running), nil
	case FormatLaneRejection:
		return LaneRejectionError(req.Reason), nil
	case FormatClaudeRejection:
		return ClaudeRejectionError(req.Reason), nil
	case FormatClaudeAcceptanceNote:
		return ClaudeAcceptanceNote, nil
	case FormatMissionAcceptanceNote:
		return MissionAcceptanceNote, nil
	case FormatMissionRejection:
		return MissionRejectionError(req.Reason), nil
	case FormatAcceptanceNote:
		return LaneAcceptanceNote, nil
	default:
		return "", fmt.Errorf("unknown format kind %q", req.Kind)
	}
}
