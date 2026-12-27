package restartplan

// HandOverRoute is the way a draining gateway gives away a finished result
// that it will not run itself.
type HandOverRoute string

const (
	// HandOverLedger returns the result's row to pending, for the next
	// running gateway to take back (MayTakeBack). The claim on the row is
	// atomic and outlives every process, so a lost acknowledgement, a hub
	// that refuses and a successor that dies can neither lose the result nor
	// deliver it twice. It needs no attached successor either: whichever
	// gateway runs next finds the row.
	HandOverLedger HandOverRoute = "ledger"
	// HandOverHub sends the event through the transport hub. It is the only
	// way for a result that no ledger row can bring back.
	HandOverHub HandOverRoute = "hub"
)

// ResolveHandOver picks the route of one event that carries a batch of
// results. Twin of gateway/completion_settlement.py::hand_over_route.
//
// rows counts the results of the batch that this gateway claimed and whose row
// the ledger still has. Claiming a result without a row succeeds (legacy
// events, interim notices), but handing it back changes nothing and the result
// is gone. One such result therefore keeps the whole batch on the hub.
func ResolveHandOver(results, rows int) HandOverRoute {
	if results > 0 && rows == results {
		return HandOverLedger
	}
	return HandOverHub
}
