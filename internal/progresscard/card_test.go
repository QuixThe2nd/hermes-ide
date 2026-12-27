package progresscard

import (
	"encoding/json"
	"fmt"
	"math/rand/v2"
	"os"
	"reflect"
	"slices"
	"strconv"
	"strings"
	"testing"
)

const defaultLimit = 1936

type scenario struct {
	Name     string     `json:"name"`
	Limit    int        `json:"limit"`
	Steps    []string   `json:"steps"`
	Open     [][]string `json:"open"`
	Closed   [][]string `json:"closed"`
	MaxCalls int        `json:"max_calls"`
}

type table struct {
	Live      map[string]string `json:"live"`
	Scenarios []scenario        `json:"scenarios"`
}

func loadTable(t *testing.T) table {
	t.Helper()
	raw, err := os.ReadFile("testdata/card_scenarios.json")
	if err != nil {
		t.Fatal(err)
	}
	var tbl table
	if err := json.Unmarshal(raw, &tbl); err != nil {
		t.Fatal(err)
	}
	if len(tbl.Scenarios) == 0 {
		t.Fatal("shared table has no scenarios")
	}
	return tbl
}

func (tbl table) isLive(line string) bool {
	for _, live := range tbl.Live {
		if line == live {
			return true
		}
	}
	return false
}

func (tbl table) expand(bubbles [][]string) [][]string {
	out := make([][]string, 0, len(bubbles))
	for _, bubble := range bubbles {
		lines := slices.Clone(bubble)
		for i, line := range lines {
			if live, ok := tbl.Live[line]; ok {
				lines[i] = live
			}
		}
		out = append(out, lines)
	}
	return out
}

// turn is one card being driven the way the agent and the pump drive it.
type turn struct {
	tbl      table
	card     *Card
	producer Producer
	calls    []call // every announced call, oldest first
}

type call struct {
	id      int
	attempt string
}

func (tbl table) newTurn(limit int) *turn {
	return &turn{tbl: tbl, card: NewCard(limit)}
}

// play feeds one step to the card.
func (tn *turn) play(t *testing.T, step string) {
	t.Helper()
	card := tn.card
	verb, arg, _ := strings.Cut(step, " ")
	switch verb {
	case "row":
		if n := tn.producer.Row(arg); n > 0 {
			card.CountRepeat(arg, n)
		} else {
			card.PlaceRow(arg)
		}
	case "fold":
		card.CountRepeat(arg, 1)
	case "llm":
		id := tn.producer.Call()
		tn.calls = append(tn.calls, call{id, arg})
		card.PlaceLive(tn.tbl.line(arg, "<llm>", "<retry>"), id)
	case "served":
		n, err := strconv.Atoi(arg)
		if err != nil {
			t.Fatal(err)
		}
		answered := tn.calls[n-1]
		card.RenameLive(tn.tbl.line(answered.attempt, "<served>", "<served retry>"), answered.id)
	case "flush", "idle":
		card.Deliver()
	case "reset", "hold":
		card.Close()
	case "refuse":
		card.Refuse()
	default:
		t.Fatalf("unknown step %q", step)
	}
	for _, bubble := range card.Bubbles {
		if err := CheckBubble(bubble, tn.tbl.isLive); err != nil {
			t.Fatalf("after %q: %v: %q", step, err, bubble)
		}
	}
}

func (tbl table) line(attempt, first, retry string) string {
	if attempt == "1" {
		return tbl.Live[first]
	}
	return tbl.Live[retry]
}

func TestSharedScenarios(t *testing.T) {
	tbl := loadTable(t)
	for _, sc := range tbl.Scenarios {
		t.Run(sc.Name, func(t *testing.T) {
			limit := sc.Limit
			if limit == 0 {
				limit = defaultLimit
			}
			tn := tbl.newTurn(limit)
			for _, step := range sc.Steps {
				tn.play(t, step)
			}
			if want := tbl.expand(sc.Open); !reflect.DeepEqual(tn.card.Bubbles, want) {
				t.Errorf("open: got %q, want %q", tn.card.Bubbles, want)
			}
			tn.card.Cancel()
			if want := tbl.expand(sc.Closed); !reflect.DeepEqual(tn.card.Bubbles, want) {
				t.Errorf("closed: got %q, want %q", tn.card.Bubbles, want)
			}
			if tn.card.Writes > sc.MaxCalls {
				t.Errorf("%d writes, at most %d allowed", tn.card.Writes, sc.MaxCalls)
			}
		})
	}
}

// randomStep picks the next step of a random turn; rows get a unique text.
func (tn *turn) randomStep(rng *rand.Rand, i int) string {
	verbs := []string{"row", "row", "row", "llm 1", "llm 1", "llm 2", "served", "served", "flush", "reset", "hold"}
	switch verb := verbs[rng.IntN(len(verbs))]; {
	case verb == "row":
		return fmt.Sprintf("row r%02d%s", i, strings.Repeat("x", rng.IntN(30)))
	case verb == "served" && len(tn.calls) == 0:
		return "flush"
	case verb == "served":
		return fmt.Sprintf("served %d", 1+rng.IntN(len(tn.calls)))
	default:
		return verb
	}
}

// Any mix of rows, calls, corrections, flushes and closes, at limits tight
// enough to split everywhere, keeps every bubble well formed (checked in
// play), shows every row exactly once and keeps rows in order. The same holds
// when the platform starts to refuse edits at any point, as in half the turns.
func TestRandomTurnsKeepEveryRowInOrder(t *testing.T) {
	tbl := loadTable(t)
	for seed := range uint64(800) {
		rng := rand.New(rand.NewPCG(seed, 0))
		tn := tbl.newTurn(50 + rng.IntN(90))
		refuseAt := rng.IntN(120)
		var want, steps []string
		for i := range 60 {
			if i == refuseAt {
				steps = append(steps, "refuse")
				tn.play(t, "refuse")
			}
			step := tn.randomStep(rng, i)
			if row, ok := strings.CutPrefix(step, "row "); ok {
				want = append(want, row)
			}
			steps = append(steps, step)
			tn.play(t, step)
		}
		tn.play(t, "flush")
		tn.card.Cancel()
		var got []string
		for _, bubble := range tn.card.Bubbles {
			for _, line := range bubble {
				if line != Gap && !tbl.isLive(line) {
					got = append(got, line)
				}
			}
		}
		if !slices.Equal(got, want) {
			t.Fatalf("seed %d: rows changed\nsteps %q\n got %q\nwant %q", seed, steps, got, want)
		}
	}
}

// A correction is only ever an edit of the line it names. Wherever a random
// turn stands, delivering one leaves the number of bubbles and every other
// line as they were, and only the newest call's line, still showing, can change.
func TestCorrectionOnlyEditsTheLineItNames(t *testing.T) {
	tbl := loadTable(t)
	renamed, dropped := 0, 0
	for seed := range uint64(400) {
		rng := rand.New(rand.NewPCG(seed, 1))
		tn := tbl.newTurn(50 + rng.IntN(90))
		var steps []string
		for i := range 60 {
			step := tn.randomStep(rng, i)
			steps = append(steps, step)
			if !strings.HasPrefix(step, "served") {
				tn.play(t, step)
				continue
			}
			tn.play(t, "flush")
			before := cloneBubbles(tn.card.Bubbles)
			live, newest := tn.card.Live, step == fmt.Sprintf("served %d", len(tn.calls))
			tn.play(t, step)
			changed := tn.card.Live != live
			tn.play(t, "flush")
			if changed && (!newest || live == "") {
				t.Fatalf("seed %d: %q renamed %q\nsteps %q", seed, step, live, steps)
			}
			if changed {
				renamed++
				last := before[len(before)-1]
				last[len(last)-1] = tn.card.Live
			} else {
				dropped++
			}
			if !reflect.DeepEqual(tn.card.Bubbles, before) {
				t.Fatalf("seed %d: %q changed more than its line\nsteps %q\n got %q\nwant %q",
					seed, step, steps, tn.card.Bubbles, before)
			}
		}
	}
	if renamed == 0 || dropped == 0 {
		t.Fatalf("turns too tame: %d renamed, %d dropped", renamed, dropped)
	}
}

func cloneBubbles(bubbles [][]string) [][]string {
	var out [][]string
	for _, bubble := range bubbles {
		out = append(out, slices.Clone(bubble))
	}
	return out
}

// A response with no announced call behind it (id 0) must not rename a line
// that was placed without an id either.
func TestRenameNeedsAnAnnouncedCall(t *testing.T) {
	card := NewCard(defaultLimit)
	card.PlaceLive("live", 0)
	if card.RenameLive("other", 0) || card.Live != "live" {
		t.Errorf("unannounced response renamed the line to %q", card.Live)
	}
	card.PlaceLive("live", 7)
	if card.RenameLive("live", 7) {
		t.Error("an unchanged name reported a correction")
	}
	if !card.RenameLive("other", 7) || card.Live != "other" {
		t.Errorf("own response did not rename the line: %q", card.Live)
	}
}

// A gap that no longer fits must vanish at the boundary, not open the next
// bubble or trail on the previous one.
func TestSplitDropsTheGapAtEveryBoundary(t *testing.T) {
	lines := []string{"aaaa", Gap, "bbbb"}
	fits := boxCost + len("aaaa\n\nbbbb")
	for limit := boxCost + len("aaaa"); limit <= fits; limit++ {
		want := [][]string{{"aaaa"}, {"bbbb"}}
		if limit == fits {
			want = [][]string{lines}
		}
		if got := Split(lines, limit); !reflect.DeepEqual(got, want) {
			t.Errorf("limit %d: got %q, want %q", limit, got, want)
		}
	}
}

func TestCheckBubbleRejectsEveryBrokenShape(t *testing.T) {
	isLive := func(line string) bool { return line == "live" }
	for name, lines := range map[string][]string{
		"empty":            {},
		"leading blank":    {Gap, "a"},
		"trailing blank":   {"a", Gap},
		"doubled blank":    {"a", Gap, Gap, "b"},
		"live not last":    {"a", "live", "b"},
		"two live lines":   {"live", "live"},
		"blank above live": {"a", Gap, "live"},
	} {
		if CheckBubble(lines, isLive) == nil {
			t.Errorf("%s accepted: %q", name, lines)
		}
	}
	if err := CheckBubble([]string{"a", Gap, "b", "live"}, isLive); err != nil {
		t.Errorf("valid bubble rejected: %v", err)
	}
}
