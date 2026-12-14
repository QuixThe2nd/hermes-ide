package workstart

// Shared-table replay surface. Every case in testdata/workstart_cases.json
// runs through Replay here; the cmd/workstart binary prints the resulting
// transcript as JSON, and tests/tools/test_workstart_go_contract.py replays
// the SAME cases through the Python runtime implementation. The two
// transcripts must match step for step.

// Case is one shared-table row. Kind selects the resolver under test:
//
//	resolve           ResolveInternalBackground (explicit may be absent)
//	work_start        WorkStartBackground
//	delivery_gate     DeliverySupported
//	capacity_message  CapacityError
//	lane_outcome      DecideLane
//	claude_rejection  ClaudeRejectionError
//	mission_rejection MissionRejectionError
type Case struct {
	Name    string   `json:"name"`
	Kind    string   `json:"kind"`
	Session *Session `json:"session,omitempty"`
	// Explicit is the internal background argument for kind=resolve;
	// HasExplicit distinguishes "absent" from an explicit JSON null.
	Explicit    any            `json:"explicit,omitempty"`
	HasExplicit bool           `json:"has_explicit,omitempty"`
	Running     int            `json:"running,omitempty"`
	Reason      string         `json:"reason,omitempty"`
	Dispatch    DispatchResult `json:"dispatch,omitempty"`
	// Want is the transcript BOTH implementations must produce.
	Want Transcript `json:"want"`
}

// Transcript is the observable outcome both implementations must produce.
// Pointer fields are always emitted once set (mirroring the Python side,
// which includes the key whenever the resolver returned a value); string
// fields follow encoding/json's omitempty, which the Python replay mirrors
// by dropping empty strings.
type Transcript struct {
	Background  *bool  `json:"background,omitempty"`
	Supported   *bool  `json:"supported,omitempty"`
	Reason      string `json:"reason,omitempty"`
	Error       string `json:"error,omitempty"`
	Mode        string `json:"mode,omitempty"`
	WorkStarted *bool  `json:"work_started,omitempty"`
}

// Replay executes one case through the Go twin and returns its transcript.
// The cmd/workstart binary prints exactly this shape; the Python contract
// test builds the same shape from the runtime functions.
func Replay(c Case) Transcript {
	session := InteractiveSession()
	if c.Session != nil {
		session = *c.Session
	}
	boolp := func(b bool) *bool { return &b }
	switch c.Kind {
	case "resolve":
		return Transcript{
			Background: boolp(ResolveInternalBackground(c.Explicit, c.HasExplicit, session)),
		}
	case "work_start":
		return Transcript{Background: boolp(WorkStartBackground(session))}
	case "delivery_gate":
		ok, reason := DeliverySupported(session)
		return Transcript{Supported: boolp(ok), Reason: reason}
	case "capacity_message":
		return Transcript{Error: CapacityError(c.Running)}
	case "lane_outcome":
		outcome := DecideLane(session, c.Dispatch)
		return Transcript{
			Mode:        string(outcome.Mode),
			WorkStarted: boolp(outcome.WorkStarted),
			Error:       outcome.Error,
		}
	case "claude_rejection":
		return Transcript{Error: ClaudeRejectionError(c.Reason)}
	case "mission_rejection":
		return Transcript{Error: MissionRejectionError(c.Reason)}
	default:
		return Transcript{Error: "unknown case kind: " + c.Kind}
	}
}
