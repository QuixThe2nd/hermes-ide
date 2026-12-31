package generations

import "fmt"

// Delivery receipts: which stamped hub deliveries the recipient generation
// provably took responsibility for.
//
// The hub stamps every delivery attempt with a per-session version BEFORE
// the socket write. Its own write result is ambiguous exactly when the
// write or the drain failed: the frame may or may not have reached the
// generation (a cancelled drain after the bytes left is the canonical
// case). The ledger is the hub-side record that resolves that ambiguity:
//
//   - Record notes one stamped attempt: session, version, recipient, and
//     the event identity the delivery carried. Versions are issued by the
//     hub from a strictly increasing per-session counter, so re-recording
//     the same (session, version) with the SAME payload is an idempotent
//     retry and with a DIFFERENT payload is a conflict the caller must
//     never produce; both leave the original entry untouched.
//   - Confirm validates a client's delivery receipt. It succeeds at most
//     once per entry, and only when the entry exists and names the asking
//     generation. An unknown version, a foreign recipient, or a replayed
//     receipt is refused WITHOUT state change — an unknown delivery id is
//     never proof of ownership, so a losing or late claim can never win
//     an entry it was not issued.
//   - Consume retires an entry whose event came back through an explicit
//     handoff. Consumption is itself proof of receipt, so a receipt that
//     arrives afterwards is unknown and refused — the handoff already
//     carried the event to its next hop, there is nothing left to drop.
//   - Matches and FindIdentity answer handoff provenance: was this version
//     issued to this generation carrying this event?
//
// Memory is bounded per session (maxPerSession, FIFO eviction of the
// oldest stamp). Eviction fails closed on the dedup side only: a receipt
// for an evicted version is refused, so the hub falls back to
// retain-and-replay — never to silently dropping a copy it cannot prove
// was received. A delivery that was received can therefore be re-served
// after capacity churn, but one that was not received is never dropped;
// loss would require purging retained copies, which eviction never does.
//
// The Python twin (gateway/generations_receipts.py) is what the hub
// runtime executes; both twins replay the shared scenario table
// (testdata/receipt-cases.json) — Go in receipts_test.go, Python in
// tests/gateway/test_generations_receipts.py.

// ReceiptEntry is one stamped delivery attempt.
type ReceiptEntry struct {
	// Version is the hub's per-session delivery stamp (1-based).
	Version int64
	// Recipient is the generation the hub wrote the delivery to.
	Recipient string
	// Kind and Value identify the event the delivery carried
	// ("message_id" / platform id, or "text" / body for id-less events).
	Kind  string
	Value string
	// Confirmed is set by the first valid receipt; later receipts of the
	// same entry are replays and are refused.
	Confirmed bool
}

// Identity is the comparable event identity of an entry.
func (e ReceiptEntry) Identity() [2]string { return [2]string{e.Kind, e.Value} }

// receiptSession holds one session's entries in stamp order.
type receiptSession struct {
	order   []int64
	entries map[int64]*ReceiptEntry
}

// DeliveryLedger is the bounded per-session receipt ledger.
type DeliveryLedger struct {
	maxPerSession int
	sessions      map[string]*receiptSession
}

// NewDeliveryLedger returns a ledger retaining at most maxPerSession
// stamps per session (oldest evicted first).
func NewDeliveryLedger(maxPerSession int) *DeliveryLedger {
	if maxPerSession <= 0 {
		panic("generations: receipt ledger capacity must be positive")
	}
	return &DeliveryLedger{maxPerSession: maxPerSession, sessions: map[string]*receiptSession{}}
}

// Record notes one stamped delivery attempt. Re-recording the same
// (session, version) is idempotent: the original entry is kept in place
// (a retry must not reorder it, extend its lifetime, or reset a
// confirmation). A same-version record with a different recipient or
// identity is a version conflict and returns an error without touching
// the ledger — the hub's counter is strictly increasing, so this can
// only mean a caller bug.
func (l *DeliveryLedger) Record(session string, version int64, recipient, kind, value string) error {
	s := l.sessions[session]
	if s == nil {
		s = &receiptSession{entries: map[int64]*ReceiptEntry{}}
		l.sessions[session] = s
	}
	if existing, ok := s.entries[version]; ok {
		if existing.Recipient == recipient && existing.Kind == kind && existing.Value == value {
			return nil
		}
		return fmt.Errorf(
			"generations: session %s version %d re-stamped with a different delivery", session, version)
	}
	s.entries[version] = &ReceiptEntry{
		Version: version, Recipient: recipient, Kind: kind, Value: value,
	}
	s.order = append(s.order, version)
	for len(s.order) > l.maxPerSession {
		oldest := s.order[0]
		s.order = s.order[1:]
		delete(s.entries, oldest)
	}
	return nil
}

// Confirm validates a delivery receipt from recipient for (session,
// version). The returned entry is non-nil only when this call is the
// first valid receipt for the entry — exactly the case where the caller
// must drop the copy it retained of the ambiguous write. Everything else
// (unknown version, foreign recipient, replayed receipt, receipt after a
// handoff consumed the stamp) reports false and changes nothing.
func (l *DeliveryLedger) Confirm(session string, version int64, recipient string) (*ReceiptEntry, bool) {
	entry := l.lookup(session, version)
	if entry == nil || entry.Recipient != recipient || entry.Confirmed {
		return nil, false
	}
	entry.Confirmed = true
	return entry, true
}

// Consume retires the stamp of an event that came back through a handoff,
// returning the removed entry. After Consume the version is unknown to
// Confirm and Matches: the handoff trail (_handoff_consumed on the hub
// side) is what acknowledges retries of the same handed-back event.
func (l *DeliveryLedger) Consume(session string, version int64) (*ReceiptEntry, bool) {
	s := l.sessions[session]
	if s == nil {
		return nil, false
	}
	entry, ok := s.entries[version]
	if !ok {
		return nil, false
	}
	delete(s.entries, version)
	for i, v := range s.order {
		if v == version {
			s.order = append(s.order[:i], s.order[i+1:]...)
			break
		}
	}
	return entry, true
}

// Get returns the live entry for a stamp, or nil when the version is
// unknown or was consumed by a handoff.
func (l *DeliveryLedger) Get(session string, version int64) *ReceiptEntry {
	return l.lookup(session, version)
}

// Matches answers handoff provenance: was this version issued to this
// generation carrying this event identity?
func (l *DeliveryLedger) Matches(session string, version int64, recipient, kind, value string) bool {
	entry := l.lookup(session, version)
	return entry != nil && entry.Recipient == recipient &&
		entry.Kind == kind && entry.Value == value
}

// FindIdentity lists, in stamp order, every live entry of the session that
// carried this event identity. Consumed stamps are gone, so a handback
// already acknowledged through the consumed trail is not double-counted.
func (l *DeliveryLedger) FindIdentity(session, kind, value string) []ReceiptEntry {
	s := l.sessions[session]
	if s == nil {
		return nil
	}
	var found []ReceiptEntry
	for _, version := range s.order {
		entry := s.entries[version]
		if entry.Kind == kind && entry.Value == value {
			found = append(found, *entry)
		}
	}
	return found
}

// SessionLen reports how many live stamps the session holds (bounded by
// the configured capacity).
func (l *DeliveryLedger) SessionLen(session string) int {
	s := l.sessions[session]
	if s == nil {
		return 0
	}
	return len(s.entries)
}

func (l *DeliveryLedger) lookup(session string, version int64) *ReceiptEntry {
	s := l.sessions[session]
	if s == nil {
		return nil
	}
	return s.entries[version]
}
