package generations

import (
	"encoding/json"
	"os"
	"testing"
)

// offerCase is one scenario of testdata/offer-cases.json, which
// tests/gateway/test_generations_receipts.py replays too.
type offerCase struct {
	Name     string    `json:"name"`
	Capacity int       `json:"capacity"`
	Ops      []offerOp `json:"ops"`
}

type offerOp struct {
	Op       string   `json:"op"` // "take" | "holder"
	Offer    string   `json:"offer"`
	Holder   string   `json:"holder"`
	Attached []string `json:"attached"`
	Stands   bool     `json:"stands"`
}

func loadOfferCases(t *testing.T) []offerCase {
	t.Helper()
	data, err := os.ReadFile("testdata/offer-cases.json")
	if err != nil {
		t.Fatal(err)
	}
	var table struct {
		Cases []offerCase `json:"cases"`
	}
	if err := json.Unmarshal(data, &table); err != nil {
		t.Fatal(err)
	}
	if len(table.Cases) == 0 {
		t.Fatal("offer case table is empty")
	}
	return table.Cases
}

func TestOfferLedgerReplaysSharedTable(t *testing.T) {
	for _, tc := range loadOfferCases(t) {
		t.Run(tc.Name, func(t *testing.T) {
			ledger := NewOfferLedger(tc.Capacity)
			for index, op := range tc.Ops {
				switch op.Op {
				case "take":
					ledger.Take(op.Offer, op.Holder)
				case "holder":
					holder, stands := ledger.Holder(op.Offer, op.Attached)
					if holder != op.Holder || stands != op.Stands {
						t.Errorf("op %d: holder = %q, %v; want %q, %v",
							index, holder, stands, op.Holder, op.Stands)
					}
				default:
					t.Fatalf("op %d: unknown op %q", index, op.Op)
				}
			}
		})
	}
}

func TestOfferLedgerRejectsNonPositiveCapacity(t *testing.T) {
	defer func() {
		if recover() == nil {
			t.Fatal("capacity 0 was accepted")
		}
	}()
	NewOfferLedger(0)
}
