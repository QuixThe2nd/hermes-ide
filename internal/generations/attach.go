package generations

// Attach: how the transport hub answers a gateway that connects as an overlap
// successor, which is a gateway that names the predecessor it takes over from.
//
// The hub records every successor when it is spawned and attests the one that
// matches its record. A hub that is replaced between the two steps never
// writes that record, and its replacement cannot tell the genuine successor
// from any other gateway. Refusing it would leave the home without a gateway
// on the hub, so it attaches as an ordinary client: it serves messages like
// every gateway does, and the hub vouches for nothing.
//
// The Python twin is OverlapSuccessorRegistry.attach in
// gateway/overlap_registry.py. Both replay testdata/attach-cases.json.

// SpawnRecord is what the hub knows about a successor it recorded.
type SpawnRecord struct {
	PID int `json:"pid"`
	// StartTime is the process start fingerprint; 0 = not readable yet.
	StartTime   int64  `json:"start_time"`
	Predecessor int    `json:"predecessor_pid"`
	Home        string `json:"gateway_home"`
}

// AttachClaim is what the connecting gateway says about itself.
type AttachClaim struct {
	PID       int    `json:"pid"`
	StartTime int64  `json:"start_time"`
	Home      string `json:"gateway_home"`
	// Predecessor is the PID it takes over from; 0 = it names none.
	Predecessor int `json:"predecessor_pid"`
	// PeerPID is the process at the other end of the socket; 0 = unknown.
	PeerPID int `json:"peer_pid"`
}

// AttachVerdict is the hub's answer to an AttachClaim.
type AttachVerdict string

const (
	// AttachAttested: the claim matches the hub's record.
	AttachAttested AttachVerdict = "attested"
	// AttachOrdinary: the hub has no record to hold against the claim. The
	// gateway gets what every client gets and is attested nothing.
	AttachOrdinary AttachVerdict = "ordinary"
	// RefuseNotSpawned: the predecessor has another successor, or none.
	RefuseNotSpawned AttachVerdict = "not_spawned"
	// RefusePeer: another process speaks for the recorded one.
	RefusePeer AttachVerdict = "peer_mismatch"
	// RefuseStale: no process with this start time runs under the PID.
	RefuseStale AttachVerdict = "stale"
	// RefuseReused: the PID belongs to a later process than the recorded one.
	RefuseReused AttachVerdict = "reused"
	// RefuseHome: the successor was spawned for another home.
	RefuseHome AttachVerdict = "other_home"
)

// DecideAttach answers claim. running maps the PID of every live process to
// its start time; a process that exited is not in it, reaped or not.
func DecideAttach(records []SpawnRecord, running map[int]int64, claim AttachClaim) AttachVerdict {
	live := func(pid int, start int64) bool { return start > 0 && running[pid] == start }
	for _, record := range records {
		if record.PID != claim.PID {
			continue
		}
		switch {
		case claim.PeerPID != 0 && claim.PeerPID != claim.PID:
			return RefusePeer
		case !live(claim.PID, claim.StartTime):
			return RefuseStale
		case record.StartTime != 0 && record.StartTime != claim.StartTime:
			return RefuseReused
		case record.Home != claim.Home:
			return RefuseHome
		}
		return AttachAttested
	}
	if claim.Predecessor <= 0 {
		return RefuseNotSpawned
	}
	for _, record := range records {
		if record.Predecessor == claim.Predecessor && record.Home == claim.Home &&
			(record.StartTime == 0 || live(record.PID, record.StartTime)) {
			// The predecessor's successor is known, and it is not this PID.
			return RefuseNotSpawned
		}
	}
	return AttachOrdinary
}
