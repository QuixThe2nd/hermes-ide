package generations

// Background completions the hub took over from the client that started
// their turn.
//
// A client offers a completion to the hub when its chat belongs to another
// generation or its own gateway is draining. If the hub's answer is lost,
// the client cannot know that the hub has it, and offers the completion
// again as a new event with a new timestamp and a new claim on the session.
// No delivery stamp links the two, so the completion's own identity does.
//
// The offer the hub took stands while the hub retains the event or while
// the generation that received it is attached. Once that generation is
// gone the hub cannot tell whether the turn ran, and the repeat is routed:
// a result told twice is better than one that is lost.
//
// The Python twin is OfferLedger in gateway/generations_receipts.py. Both
// replay testdata/offer-cases.json.

// OfferLedger maps each taken offer to the generation holding it. The
// holder is empty while the hub retains the event itself.
type OfferLedger struct {
	capacity int
	order    []string
	holders  map[string]string
}

// NewOfferLedger returns a ledger that forgets the oldest offer beyond
// capacity.
func NewOfferLedger(capacity int) *OfferLedger {
	if capacity <= 0 {
		panic("generations: offer ledger capacity must be positive")
	}
	return &OfferLedger{capacity: capacity, holders: map[string]string{}}
}

// Take notes that the hub accepted offer and who holds it now. A repeat
// that had to be routed again replaces the holder and keeps its age.
func (l *OfferLedger) Take(offer, holder string) {
	if _, known := l.holders[offer]; !known {
		l.order = append(l.order, offer)
	}
	l.holders[offer] = holder
	for len(l.order) > l.capacity {
		delete(l.holders, l.order[0])
		l.order = l.order[1:]
	}
}

// Holder answers a repeated offer: who holds the copy already taken, and
// whether that copy still stands. When it does not, the caller routes the
// offer as if it were the first.
func (l *OfferLedger) Holder(offer string, attached []string) (string, bool) {
	holder, known := l.holders[offer]
	if !known || holder == "" {
		return "", known
	}
	for _, generation := range attached {
		if generation == holder {
			return holder, true
		}
	}
	return "", false
}
