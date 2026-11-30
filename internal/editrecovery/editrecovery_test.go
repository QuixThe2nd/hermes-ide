package editrecovery

import (
	"encoding/json"
	"os"
	"testing"
)

type contractTable struct {
	Contract struct {
		Outcomes       []string `json:"outcomes"`
		NotFoundKind   string   `json:"not_found_kind"`
	} `json:"contract"`
	Cases []struct {
		Name              string `json:"name"`
		Success           bool   `json:"success"`
		ErrorKind         string `json:"error_kind"`
		Retryable         bool   `json:"retryable"`
		ChatLevelNotFound bool   `json:"chat_level_not_found"`
		RepostAttempted   bool   `json:"repost_attempted"`
		Outcome           string `json:"outcome"`
	} `json:"cases"`
}

func loadTable(t *testing.T) contractTable {
	t.Helper()
	data, err := os.ReadFile("testdata/outcomes.json")
	if err != nil {
		t.Fatalf("read outcomes.json: %v", err)
	}
	var table contractTable
	if err := json.Unmarshal(data, &table); err != nil {
		t.Fatalf("unmarshal outcomes.json: %v", err)
	}
	return table
}

func TestContractTagsMatchTheSharedTable(t *testing.T) {
	table := loadTable(t)
	if table.Contract.NotFoundKind != ErrorKindNotFound {
		t.Fatalf("not_found_kind mismatch: table=%q code=%q", table.Contract.NotFoundKind, ErrorKindNotFound)
	}
	for _, o := range table.Contract.Outcomes {
		if !ValidOutcome(Outcome(o)) {
			t.Fatalf("outcome %q not valid", o)
		}
	}
}

func TestEditRecoveryScenarios(t *testing.T) {
	table := loadTable(t)
	for _, c := range table.Cases {
		c := c
		t.Run(c.Name, func(t *testing.T) {
			got := Decide(Decision{
				Success:           c.Success,
				ErrorKind:         c.ErrorKind,
				Retryable:         c.Retryable,
				ChatLevelNotFound: c.ChatLevelNotFound,
				RepostAttempted:   c.RepostAttempted,
			})
			if string(got) != c.Outcome {
				t.Fatalf("Decide = %q, want %q", got, c.Outcome)
			}
		})
	}
}

func TestLandedEditIsNone(t *testing.T) {
	got := Decide(Decision{Success: true})
	if got != OutcomeNone {
		t.Fatalf("got %q, want %q", got, OutcomeNone)
	}
}

func TestRetryableIsRetry(t *testing.T) {
	got := Decide(Decision{Success: false, ErrorKind: "transient", Retryable: true})
	if got != OutcomeRetry {
		t.Fatalf("got %q, want %q", got, OutcomeRetry)
	}
}

func TestMessageLevelNotFoundIsRepost(t *testing.T) {
	got := Decide(Decision{Success: false, ErrorKind: ErrorKindNotFound, Retryable: false})
	if got != OutcomeRepost {
		t.Fatalf("got %q, want %q", got, OutcomeRepost)
	}
}

func TestChatLevelNotFoundIsGiveUp(t *testing.T) {
	got := Decide(Decision{Success: false, ErrorKind: ErrorKindNotFound, ChatLevelNotFound: true})
	if got != OutcomeGiveUp {
		t.Fatalf("got %q, want %q", got, OutcomeGiveUp)
	}
}

func TestRepostAlreadyAttemptedIsGiveUp(t *testing.T) {
	got := Decide(Decision{Success: false, ErrorKind: ErrorKindNotFound, RepostAttempted: true})
	if got != OutcomeGiveUp {
		t.Fatalf("got %q, want %q", got, OutcomeGiveUp)
	}
}

func TestOtherKindsAreGiveUp(t *testing.T) {
	for _, kind := range []string{"forbidden", "too_long", "bad_format", "unknown"} {
		got := Decide(Decision{Success: false, ErrorKind: kind})
		if got != OutcomeGiveUp {
			t.Fatalf("kind %q: got %q, want %q", kind, got, OutcomeGiveUp)
		}
	}
}

func TestEveryOutcomeInTableIsValid(t *testing.T) {
	table := loadTable(t)
	for _, c := range table.Cases {
		if !ValidOutcome(Outcome(c.Outcome)) {
			t.Fatalf("case %q outcome %q invalid", c.Name, c.Outcome)
		}
	}
	if ErrorKindNotFound != table.Contract.NotFoundKind {
		t.Fatalf("ErrorKindNotFound %q != table %q", ErrorKindNotFound, table.Contract.NotFoundKind)
	}
}

// TestDecideIsTotalAndOrdered walks every input combination. The nine-row table
// cannot prove totality or the precedence order, and both are load-bearing: a
// gap would fall through to an undeclared outcome, and a wrong order either
// reposts into a dead chat or leaves a deleted bubble frozen.
func TestDecideIsTotalAndOrdered(t *testing.T) {
	bools := []bool{false, true}
	kinds := []string{"", ErrorKindNotFound, "forbidden", "too_long", "transient", "unknown"}
	for _, success := range bools {
		for _, kind := range kinds {
			for _, retryable := range bools {
				for _, chatGone := range bools {
					for _, reposted := range bools {
						in := Decision{
							Success: success, ErrorKind: kind, Retryable: retryable,
							ChatLevelNotFound: chatGone, RepostAttempted: reposted,
						}
						got := Decide(in)
						if !ValidOutcome(got) {
							t.Fatalf("Decide(%+v) = %q, not a declared outcome", in, got)
						}
						if success && got != OutcomeNone {
							t.Fatalf("a landed edit must be OutcomeNone: got %q for %+v", got, in)
						}
						if !success && retryable && got != OutcomeRetry {
							t.Fatalf("a retryable failure must never repost: got %q for %+v", got, in)
						}
						wantRepost := !success && !retryable && kind == ErrorKindNotFound &&
							!chatGone && !reposted
						if (got == OutcomeRepost) != wantRepost {
							t.Fatalf("repost reach wrong for %+v: got %q", in, got)
						}
					}
				}
			}
		}
	}
}
