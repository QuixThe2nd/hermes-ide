package generations

import (
	"encoding/json"
	"fmt"
	"os"
	"slices"
	"testing"
)

// identityCase is one row of testdata/identity-cases.json, which
// tests/gateway/test_generations_receipts.py replays too.
type identityCase struct {
	Name    string `json:"name"`
	Event   Event  `json:"event"`
	Later   Event  `json:"later"`
	Kind    string `json:"kind"`
	Value   string `json:"value"`
	Repeats bool   `json:"repeats"`
}

func TestEventIdentityReplaysSharedTable(t *testing.T) {
	data, err := os.ReadFile("testdata/identity-cases.json")
	if err != nil {
		t.Fatal(err)
	}
	var table struct {
		Cases []identityCase `json:"cases"`
	}
	if err := json.Unmarshal(data, &table); err != nil {
		t.Fatal(err)
	}
	if len(table.Cases) == 0 {
		t.Fatal("identity case table is empty")
	}
	for _, tc := range table.Cases {
		t.Run(tc.Name, func(t *testing.T) {
			if kind, value := tc.Event.Identity(); kind != tc.Kind || value != tc.Value {
				t.Errorf("identity = %q %q, want %q %q", kind, value, tc.Kind, tc.Value)
			}
			if got := tc.Event.RepeatsOffer(tc.Later); got != tc.Repeats {
				t.Errorf("repeats = %v, want %v", got, tc.Repeats)
			}
		})
	}
}

// offerHub keeps results the way a hub must: it retains what nobody can take
// and routes it again at the next attach, without asking the ledger whether
// its own record is a repeat.
type offerHub struct {
	ledger    *OfferLedger
	attached  []string
	retained  []string
	delivered []string
}

func (h *offerHub) route(offer string) bool {
	if len(h.attached) == 0 {
		h.ledger.Take(offer, "")
		return false
	}
	h.ledger.Take(offer, h.attached[len(h.attached)-1])
	h.delivered = append(h.delivered, offer)
	return true
}

func (h *offerHub) offer(offer string) {
	if _, stands := h.ledger.Holder(offer, h.attached); !stands && !h.route(offer) {
		h.retained = append(h.retained, offer)
	}
}

func (h *offerHub) attach(generation string) {
	h.attached = append(h.attached, generation)
	h.retained = slices.DeleteFunc(h.retained, h.route)
}

// TestRetainedOffersArriveOnce walks every order of offers, repeats and an
// attach. As long as no receiver detaches, each result arrives exactly once,
// however often its client repeats the offer.
func TestRetainedOffersArriveOnce(t *testing.T) {
	const steps = 5
	for order := range 1 << (2 * steps) {
		hub := &offerHub{ledger: NewOfferLedger(8)}
		var offered []string
		var history []string
		for step := range steps {
			switch choice := order >> (2 * step) & 3; choice {
			case 0:
				if len(hub.attached) == 0 {
					hub.attach("new")
				}
				history = append(history, "attach")
			default:
				name := fmt.Sprintf("P%d", choice)
				hub.offer(name)
				if !slices.Contains(offered, name) {
					offered = append(offered, name)
				}
				history = append(history, name)
			}
		}
		if len(hub.attached) == 0 {
			hub.attach("new")
		}
		slices.Sort(offered)
		slices.Sort(hub.delivered)
		if !slices.Equal(hub.delivered, offered) || len(hub.retained) != 0 {
			t.Fatalf("%v: delivered %v, retained %v, want each of %v once",
				history, hub.delivered, hub.retained, offered)
		}
	}
}
