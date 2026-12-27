package generations

// Placement of work a draining generation may no longer start.
//
// A restart chain outlives its links: B restarts into C, C restarts into D
// and exits while B still finishes a turn. What B does with a new event must
// therefore follow from the whole array, never from the one successor B
// spawned itself:
//
//   - while any newer generation lives or is being started, the event goes
//     to the hub, which routes it to that generation or holds it for the
//     next one to attach (TakerExpected);
//   - the hub never moves handed-over work backwards. A generation that was
//     started before the sender is barred even when it is the only one
//     attached: holding the event is correct, giving it to a gateway that is
//     itself about to exit is not. The one exception is the generation that
//     still runs the session's turn, because a busy session never moves. A
//     gateway of another home is always barred (HandoffBarred);
//   - only a person can act on a refusal. An event nobody typed is kept and
//     offered again instead (Place).
//
// The Python twin (gateway/generations.py) is what the gateway and the hub
// execute; both replay testdata/drain-cases.json.

// NewerThan returns the newest live generation spawned after me, or nil. An
// ancestor is never newer, whatever sequence a damaged history gave it.
func (a Array) NewerThan(me int) *Generation {
	newest := a.NewestLiveOther(me)
	if newest == nil {
		return nil
	}
	if mine := a.ByPID(me); mine != nil && newest.SpawnSeq <= mine.SpawnSeq {
		return nil
	}
	for _, pid := range a.AncestorsOf(me) {
		if pid == newest.PID {
			return nil
		}
	}
	return newest
}

// DrainState is what a draining generation knows without asking the hub.
type DrainState struct {
	// Restarting is false for a plain shutdown, which keeps no watch over
	// successors: the hub holds its events for whichever gateway comes next.
	Restarting bool `json:"restarting,omitempty"`
	// SuccessorStarted holds from the spawn until the exit is noticed.
	SuccessorStarted bool `json:"successor_started,omitempty"`
	// SuccessorSpawning covers the first spawn and every replacement.
	SuccessorSpawning bool `json:"successor_spawning,omitempty"`
}

// TakerExpected answers whether the hub has, or is about to have, a newer
// generation for an event that me hands over.
func TakerExpected(st DrainState, a Array, me int) bool {
	if !st.Restarting || st.SuccessorStarted || st.SuccessorSpawning {
		return true
	}
	return a.NewerThan(me) != nil
}

// HandoffBarred lists the attached generations that must not receive work of
// session handed over by a gateway process started at startTime for home, and
// held before by the generations on trail. Processes are compared, not attach
// order: a draining generation that reconnects attaches last. Unknown start
// times and homes bar nothing, and neither does an equal start time, which is
// the sender itself after a reconnect.
//
// A generation on the trail is barred too, except a newer one: it returned the
// event only because the sender was running the session's turn then. That turn
// is over, and the newer generation cannot return the event again, because the
// sender is on the trail as well.
func HandoffBarred(st RoutingState, session string, trail []string, startTime int64, home string) []string {
	visited := exclusionSet(trail)
	barred := make([]string, 0, len(st.Attached)) // non-nil: [] in JSON
	for _, g := range st.Attached {
		known := startTime > 0 && g.StartTime > 0
		older := known && g.StartTime < startTime && st.Owners[session] != g.ID
		returned := visited[g.ID] && !(known && g.StartTime > startTime)
		foreign := home != "" && g.Home != "" && g.Home != home
		if g.ID != "" && (foreign || older || returned) {
			barred = append(barred, g.ID)
		}
	}
	return barred
}

// Holder is the generation an event belongs to after a handoff: the sender, or
// the one with targetPID that the event is returned to. HandoffBarred asks for
// its process, so that a returned event may move forward again even when the
// target dies before it could read it. The zero value, for a generation that
// is not attached, makes the whole trail barred.
func Holder(st RoutingState, sender string, targetPID int) AttachedGeneration {
	for _, g := range st.Attached {
		if g.ID == sender && targetPID <= 0 || g.PID == targetPID && targetPID > 0 {
			return g
		}
	}
	return AttachedGeneration{}
}

// Placement is what happens to an event no other generation took.
type Placement string

const (
	// Park keeps the event in this generation's queue for the next offer.
	Park Placement = "park"
	// Decline leaves it with the durable store it came from, which offers it
	// again; keeping a second copy here would deliver it twice.
	Decline Placement = "decline"
	// Refuse tells the sender, who can send the message again.
	Refuse Placement = "refuse"
)

// Place decides for an event that this generation may not run and could not
// hand over. stored: a durable store offers the event again until a turn
// receives it. internal: no person sent it. queued: its sender was already
// told that it is queued, so a refusal comes too late.
func Place(stored, internal, queued bool) Placement {
	switch {
	case stored:
		return Decline
	case internal || queued:
		return Park
	default:
		return Refuse
	}
}
