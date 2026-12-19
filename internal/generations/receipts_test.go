package generations

import (
	"encoding/json"
	"os"
	"reflect"
	"testing"
)

// receiptCase is one shared receipt-ledger scenario. The identical table
// is replayed against the Python twin by
// tests/gateway/test_generations_receipts.py; a case failing here means
// the canonical statement changed, a case failing only there means the
// twin drifted.
type receiptCase struct {
	Name     string     `json:"name"`
	Capacity int        `json:"capacity"`
	Ops      []receiptOp `json:"ops"`
}

type receiptOp struct {
	Op        string `json:"op"`
	Session   string `json:"session"`
	Version   int64  `json:"version"`
	Recipient string `json:"recipient"`
	Kind      string `json:"kind"`
	Value     string `json:"value"`
	Expect    any    `json:"expect"`
	New       bool   `json:"new"`
	Found     bool   `json:"found"`
}

func loadReceiptTable(t *testing.T) []receiptCase {
	t.Helper()
	raw, err := os.ReadFile("testdata/receipt-cases.json")
	if err != nil {
		t.Fatalf("read receipt table: %v", err)
	}
	var doc struct {
		Cases []receiptCase `json:"cases"`
	}
	if err := json.Unmarshal(raw, &doc); err != nil {
		t.Fatalf("parse receipt table: %v", err)
	}
	if len(doc.Cases) == 0 {
		t.Fatal("shared receipt table is empty")
	}
	return doc.Cases
}

// TestReceiptSharedTable replays every shared scenario against the Go twin.
func TestReceiptSharedTable(t *testing.T) {
	for _, tc := range loadReceiptTable(t) {
		t.Run(tc.Name, func(t *testing.T) {
			replayReceiptCase(t, tc)
		})
	}
}

func replayReceiptCase(t *testing.T, tc receiptCase) {
	t.Helper()
	ledger := NewDeliveryLedger(tc.Capacity)
	for i, op := range tc.Ops {
		switch op.Op {
		case "record":
			err := ledger.Record(op.Session, op.Version, op.Recipient, op.Kind, op.Value)
			switch expect := op.Expect.(string); expect {
			case "ok":
				if err != nil {
					t.Fatalf("op %d record: unexpected conflict: %v", i, err)
				}
			case "conflict":
				if err == nil {
					t.Fatalf("op %d record: expected conflict, got none", i)
				}
			default:
				t.Fatalf("op %d record: unknown expectation %q", i, expect)
			}
		case "confirm":
			entry, isNew := ledger.Confirm(op.Session, op.Version, op.Recipient)
			if isNew != op.New {
				t.Fatalf("op %d confirm: new=%v, want %v", i, isNew, op.New)
			}
			if (entry != nil) != op.New {
				t.Fatalf("op %d confirm: entry returned %v, new %v", i, entry != nil, op.New)
			}
		case "consume":
			_, found := ledger.Consume(op.Session, op.Version)
			if found != op.Found {
				t.Fatalf("op %d consume: found=%v, want %v", i, found, op.Found)
			}
		case "matches":
			if got := ledger.Matches(op.Session, op.Version, op.Recipient, op.Kind, op.Value); got != op.Expect.(bool) {
				t.Fatalf("op %d matches: got %v, want %v", i, got, op.Expect)
			}
		case "find_identity":
			found := ledger.FindIdentity(op.Session, op.Kind, op.Value)
			got := make([][2]any, 0, len(found))
			for _, entry := range found {
				got = append(got, [2]any{entry.Version, entry.Recipient})
			}
			want := pairs(t, i, op.Expect)
			if !reflect.DeepEqual(got, want) {
				t.Fatalf("op %d find_identity: got %v, want %v", i, got, want)
			}
		case "len":
			if got := ledger.SessionLen(op.Session); int64(got) != int64(number(t, i, op.Expect)) {
				t.Fatalf("op %d len: got %d, want %v", i, got, op.Expect)
			}
		default:
			t.Fatalf("op %d: unknown op %q", i, op.Op)
		}
	}
}

func number(t *testing.T, op int, v any) float64 {
	t.Helper()
	n, ok := v.(float64)
	if !ok {
		t.Fatalf("op %d: expected a number, got %T", op, v)
	}
	return n
}

func pairs(t *testing.T, op int, v any) [][2]any {
	t.Helper()
	rows, ok := v.([]any)
	if !ok {
		t.Fatalf("op %d: expected a list of pairs, got %T", op, v)
	}
	out := make([][2]any, 0, len(rows))
	for _, row := range rows {
		pair, ok := row.([]any)
		if !ok || len(pair) != 2 {
			t.Fatalf("op %d: malformed pair %v", op, row)
		}
		out = append(out, [2]any{int64(number(t, op, pair[0])), pair[1].(string)})
	}
	return out
}

// TestReceiptLedgerRejectsNonPositiveCapacity: capacity is a bound, not a
// suggestion; a zero bound would silently drop every stamp.
func TestReceiptLedgerRejectsNonPositiveCapacity(t *testing.T) {
	defer func() {
		if recover() == nil {
			t.Fatal("expected a panic for non-positive capacity")
		}
	}()
	NewDeliveryLedger(0)
}

// TestReceiptLedgerEvictionKeepsStampOrder: eviction removes the oldest
// stamp regardless of confirmations, so FindIdentity always reports the
// surviving stamps in issue order.
func TestReceiptLedgerEvictionKeepsStampOrder(t *testing.T) {
	ledger := NewDeliveryLedger(3)
	for version := int64(1); version <= 5; version++ {
		if err := ledger.Record("s", version, "A", "message_id", "m"); err != nil {
			t.Fatalf("record %d: %v", version, err)
		}
	}
	if _, isNew := ledger.Confirm("s", 4, "A"); !isNew {
		t.Fatal("confirm of surviving stamp must succeed")
	}
	found := ledger.FindIdentity("s", "message_id", "m")
	var versions []int64
	for _, entry := range found {
		versions = append(versions, entry.Version)
	}
	if want := []int64{3, 4, 5}; !reflect.DeepEqual(versions, want) {
		t.Fatalf("survivors: got %v, want %v", versions, want)
	}
	if !found[1].Confirmed {
		t.Fatal("confirmation must survive eviction of older stamps")
	}
}

// TestReceiptLedgerConsumeOutOfOrder: consuming a middle stamp must not
// disturb the order of the survivors.
func TestReceiptLedgerConsumeOutOfOrder(t *testing.T) {
	ledger := NewDeliveryLedger(4)
	for version := int64(1); version <= 3; version++ {
		if err := ledger.Record("s", version, "A", "message_id", "m"); err != nil {
			t.Fatalf("record %d: %v", version, err)
		}
	}
	if _, found := ledger.Consume("s", 2); !found {
		t.Fatal("consume of live stamp must be found")
	}
	if err := ledger.Record("s", 4, "A", "message_id", "m"); err != nil {
		t.Fatalf("record 4: %v", err)
	}
	found := ledger.FindIdentity("s", "message_id", "m")
	var versions []int64
	for _, entry := range found {
		versions = append(versions, entry.Version)
	}
	if want := []int64{1, 3, 4}; !reflect.DeepEqual(versions, want) {
		t.Fatalf("survivors: got %v, want %v", versions, want)
	}
}
