package restartplan

import "testing"

// handOverCase carries the shared-table fields of the hand_over op.
type handOverCase struct {
	Results     int           `json:"results"`
	Rows        int           `json:"rows"`
	ExpectRoute HandOverRoute `json:"expect_route"`
}

func checkHandOverCase(t *testing.T, tc sharedCase) {
	t.Helper()
	if tc.ExpectRoute == "" {
		t.Fatalf("hand_over case %q has no expectation", tc.Name)
	}
	if got := ResolveHandOver(tc.Results, tc.Rows); got != tc.ExpectRoute {
		t.Fatalf("ResolveHandOver(%d, %d) = %q, want %q", tc.Results, tc.Rows, got, tc.ExpectRoute)
	}
}

// TestHandOverNeverStrandsAResultWithoutARow walks every small batch. A result
// goes to the ledger only when the ledger can give every result of its batch
// back; counting more rows than results is a caller bug and must not do it.
func TestHandOverNeverStrandsAResultWithoutARow(t *testing.T) {
	for results := -1; results <= 6; results++ {
		for rows := -1; rows <= results+2; rows++ {
			route := ResolveHandOver(results, rows)
			if complete := results > 0 && rows == results; (route == HandOverLedger) != complete {
				t.Fatalf("%d results, %d rows: %q", results, rows, route)
			}
		}
	}
}

// TestLedgerHandOverHasOneTaker follows a result that went to the ledger while
// the gateway that returned it stays alive for minutes, which is the case that
// used to wait for that gateway's exit. The row is free after one pause, and
// from the moment one gateway claims it nobody else may take it, however many
// ask and whatever happened to the messages between the processes.
func TestLedgerHandOverHasOneTaker(t *testing.T) {
	if route := ResolveHandOver(1, 1); route != HandOverLedger {
		t.Fatalf("a stored result went to %q", route)
	}
	row := PendingResult{Returns: 1, OwnerAlive: true}
	takers := 0
	for second := 0.0; second <= 540; second++ {
		if !MayTakeBack(row) {
			row.IdleSeconds++
			if row.ClaimAgeSeconds != nil {
				// The taker renews its claim until its turn starts.
				renewed := 0.0
				row.ClaimAgeSeconds = &renewed
			}
			continue
		}
		if second > RetryPause(1) {
			t.Fatalf("the row became free only after %v s", second)
		}
		takers++
		claimed := 0.0
		row.ClaimAgeSeconds, row.IdleSeconds = &claimed, 0
	}
	if takers != 1 {
		t.Fatalf("%d gateways took the result, want 1", takers)
	}
}
