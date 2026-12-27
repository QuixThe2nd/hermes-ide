package restartplan

import (
	"math"
	"testing"
)

// takeBackCase carries the shared-table fields of the take-back ops.
type takeBackCase struct {
	Returns         int      `json:"returns"`
	OwnerAlive      bool     `json:"owner_alive"`
	ClaimAgeSeconds *float64 `json:"claim_age_seconds"`
	IdleSeconds     float64  `json:"idle_seconds"`
	ExpectTake      *bool    `json:"expect_take"`
	Refusals        int      `json:"refusals"`
	ExpectPause     *float64 `json:"expect_pause_seconds"`
}

func checkTakeBackCase(t *testing.T, tc sharedCase) {
	t.Helper()
	switch {
	case tc.Op == "take_back" && tc.ExpectTake != nil:
		row := PendingResult{tc.Returns, tc.OwnerAlive, tc.ClaimAgeSeconds, tc.IdleSeconds}
		if got := MayTakeBack(row); got != *tc.ExpectTake {
			t.Fatalf("MayTakeBack(%+v) = %t, want %t", row, got, *tc.ExpectTake)
		}
	case tc.Op == "retry_pause" && tc.ExpectPause != nil:
		if got := RetryPause(tc.Refusals); got != *tc.ExpectPause {
			t.Fatalf("RetryPause(%d) = %v, want %v", tc.Refusals, got, *tc.ExpectPause)
		}
	default:
		t.Fatalf("%s case %q has no expectation", tc.Op, tc.Name)
	}
}

// TestRetryPauseGrowsToItsBound pins the pace of a result that is refused for
// a long time: never faster than before, never slower than the bound, and
// never an overflow, however long the adapter stays away.
func TestRetryPauseGrowsToItsBound(t *testing.T) {
	previous := RetryPause(0)
	for refusals := 1; refusals <= 5000; refusals++ {
		pause := RetryPause(refusals)
		if pause < previous || pause < 1 || pause > retryPauseMaxSeconds {
			t.Fatalf("RetryPause(%d) = %v after %v, want a growing pause in [1, %v]",
				refusals, pause, previous, retryPauseMaxSeconds)
		}
		previous = pause
	}
	if previous != retryPauseMaxSeconds || RetryPause(math.MaxInt) != retryPauseMaxSeconds {
		t.Fatalf("a result refused forever settles at %v, want %v", previous, retryPauseMaxSeconds)
	}
}

// TestLiveOwnerKeepsItsResult walks every age and claim state of a row whose
// process still runs and never handed it back. None may free it: a CLI can
// leave a result queued for hours before its next prompt.
func TestLiveOwnerKeepsItsResult(t *testing.T) {
	fresh, expired := 1.0, CompletionClaimMaxSeconds+1
	for _, claim := range []*float64{nil, &fresh, &expired} {
		for _, idle := range []float64{-5, 0, 1, retryPauseMaxSeconds, 1e6} {
			if row := (PendingResult{0, true, claim, idle}); MayTakeBack(row) {
				t.Fatalf("MayTakeBack(%+v) took a result out of a live process's hands", row)
			}
		}
	}
}

// TestDeadOwnersResultIsFreeOnceItsClaimExpires covers the row a crash leaves
// behind. Its process never handed it back, so only that process's death
// frees it, but a consumer that claimed the row may still be alive: the row
// is free exactly when the ledger would let someone else claim it.
func TestDeadOwnersResultIsFreeOnceItsClaimExpires(t *testing.T) {
	if !MayTakeBack(PendingResult{}) {
		t.Fatal("an unclaimed result of a dead process was left behind")
	}
	for age := -5.0; age <= 2*CompletionClaimMaxSeconds; age += 0.5 {
		row := PendingResult{ClaimAgeSeconds: &age}
		if got, want := MayTakeBack(row), age > CompletionClaimMaxSeconds; got != want {
			t.Fatalf("claimed %v s ago: MayTakeBack = %t, want %t", age, got, want)
		}
	}
}

// TestReturnedResultIsTakenBackOnceItsPauseIsOver follows a result through
// one refusal after the other: every return makes it available again, whether
// or not its process still runs, but not before that return's pause is over.
func TestReturnedResultIsTakenBackOnceItsPauseIsOver(t *testing.T) {
	for returns := 1; returns <= 12; returns++ {
		for _, ownerAlive := range []bool{true, false} {
			row := PendingResult{Returns: returns, OwnerAlive: ownerAlive}
			row.IdleSeconds = RetryPause(returns) - 0.5
			if MayTakeBack(row) {
				t.Fatalf("MayTakeBack(%+v) did not wait for the pause", row)
			}
			row.IdleSeconds = RetryPause(returns)
			if !MayTakeBack(row) {
				t.Fatalf("MayTakeBack(%+v) left a returned result behind", row)
			}
			claim := 0.0
			if row.ClaimAgeSeconds = &claim; MayTakeBack(row) {
				t.Fatalf("MayTakeBack(%+v) took a result its new consumer just claimed", row)
			}
		}
	}
}

// TestRefusedResultIsOfferedUntilASessionSlotIsFree plays a full session cap
// for up to an hour, on the ticks of the watcher that offers the result. The
// chat is not told about a refusal, so nobody will ask for the result: the
// offers must neither stop nor flood the gateway, each refusal must leave a
// restart free to go ahead, and a freed slot must be used within one pause.
func TestRefusedResultIsOfferedUntilASessionSlotIsFree(t *testing.T) {
	const tick = 2.0
	for freedAt := 0.0; freedAt <= 3600; freedAt += 10 {
		latest := freedAt + retryPauseMaxSeconds + tick
		row, returnedAt := PendingResult{Returns: 1, OwnerAlive: true}, 0.0
		offers, delivered := 0, false
		for now := tick; now <= latest && !delivered; now += tick {
			row.IdleSeconds = now - returnedAt
			if !MayTakeBack(row) {
				continue
			}
			offers++
			if now >= freedAt {
				delivered = SettleAcceptedResult(TurnStarted, false) == OutcomeDelivered
				continue
			}
			if refusal := SettleAcceptedResult(TurnRefused, true); !OutcomeReleasesHold(refusal) {
				t.Fatalf("a refusal after %v s ended as %q and holds the restart", now, refusal)
			}
			row.Returns, returnedAt = row.Returns+1, now
		}
		if !delivered {
			t.Fatalf("slot free after %v s: still undelivered at %v s, %d offers", freedAt, latest, offers)
		}
		if most := 6 + freedAt/retryPauseMaxSeconds; float64(offers) > most {
			t.Fatalf("slot free after %v s: %d offers, want at most %v", freedAt, offers, most)
		}
	}
}
