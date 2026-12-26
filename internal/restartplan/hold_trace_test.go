package restartplan

import (
	"slices"
	"testing"
)

// holdTraceCase carries the shared-table fields of the hold_trace op.
type holdTraceCase struct {
	Steps       []HoldStep `json:"steps"`
	ExpectHolds []bool     `json:"expect_holds"`
}

func checkHoldTraceCase(t *testing.T, tc sharedCase) {
	t.Helper()
	got, err := TraceHold(tc.Steps)
	if err != nil || len(got) == 0 || !slices.Equal(got, tc.ExpectHolds) {
		t.Fatalf("TraceHold(%v) = %v, %v, want %v", tc.Steps, got, err, tc.ExpectHolds)
	}
}

// TestOneResultNeverHoldsARestartPastItsBound refuses and re-accepts one
// result at every pace up to the bound and adds up how long it held a restart
// in total. Neither the pace nor a gap between return and acceptance may buy
// it more than one window, whether it was published here or restored.
func TestOneResultNeverHoldsARestartPastItsBound(t *testing.T) {
	const bound = int(CompletionHoldMaxSeconds)
	for _, first := range []string{"published", "accepted"} {
		for pace := 1; pace <= bound+1; pace++ {
			steps := []HoldStep{{0, first}}
			for second := 1; second <= 4*bound; second++ {
				event := "waiting"
				if second%pace == 0 {
					steps = append(steps, HoldStep{float64(second), "returned"})
					event = "accepted"
				}
				steps = append(steps, HoldStep{float64(second), event})
			}
			held, err := TraceHold(steps)
			if err != nil {
				t.Fatal(err)
			}
			for i, step := range steps {
				if want := int(step.At) < bound && step.Event != "returned"; held[i] != want {
					t.Fatalf("%s at 0, refused every %d s: held = %t at %v s after %q, want %t",
						first, pace, held[i], step.At, step.Event, want)
				}
			}
		}
	}
}

// TestTraceHoldRejectsUnknownEvents keeps a typo in the shared table from
// reading as a step in which nothing happened.
func TestTraceHoldRejectsUnknownEvents(t *testing.T) {
	if held, err := TraceHold([]HoldStep{{0, "published"}, {1, "Returned"}}); err == nil {
		t.Fatalf("TraceHold accepted an unknown event and answered %v", held)
	}
}
