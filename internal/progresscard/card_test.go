package progresscard

import (
	"encoding/json"
	"fmt"
	"math/rand/v2"
	"os"
	"reflect"
	"slices"
	"strings"
	"testing"
)

const defaultLimit = 1936

type scenario struct {
	Name   string     `json:"name"`
	Limit  int        `json:"limit"`
	Steps  []string   `json:"steps"`
	Open   [][]string `json:"open"`
	Closed [][]string `json:"closed"`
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

// play feeds one step to the card the way the agent and the pump would.
func (tbl table) play(t *testing.T, card *Card, producer *Producer, step string) {
	t.Helper()
	verb, arg, _ := strings.Cut(step, " ")
	switch verb {
	case "row":
		if n := producer.Row(arg); n > 0 {
			card.CountRepeat(arg, n)
		} else {
			card.PlaceRow(arg)
		}
	case "fold":
		card.CountRepeat(arg, 1)
	case "llm":
		producer.Call()
		live := tbl.Live["<llm>"]
		if arg != "1" {
			live = tbl.Live["<retry>"]
		}
		card.PlaceLive(live)
	case "flush", "idle":
		card.Deliver()
	case "reset", "hold":
		card.Close()
	default:
		t.Fatalf("unknown step %q", step)
	}
	for _, bubble := range card.Bubbles {
		if err := CheckBubble(bubble, tbl.isLive); err != nil {
			t.Fatalf("after %q: %v: %q", step, err, bubble)
		}
	}
}

func TestSharedScenarios(t *testing.T) {
	tbl := loadTable(t)
	for _, sc := range tbl.Scenarios {
		t.Run(sc.Name, func(t *testing.T) {
			limit := sc.Limit
			if limit == 0 {
				limit = defaultLimit
			}
			card, producer := NewCard(limit), &Producer{}
			for _, step := range sc.Steps {
				tbl.play(t, card, producer, step)
			}
			if want := tbl.expand(sc.Open); !reflect.DeepEqual(card.Bubbles, want) {
				t.Errorf("open: got %q, want %q", card.Bubbles, want)
			}
			card.Cancel()
			if want := tbl.expand(sc.Closed); !reflect.DeepEqual(card.Bubbles, want) {
				t.Errorf("closed: got %q, want %q", card.Bubbles, want)
			}
		})
	}
}

// Any mix of rows, calls, flushes and closes, at limits tight enough to split
// everywhere, keeps every bubble well formed (checked in play), loses no row
// and keeps rows in order.
func TestRandomTurnsKeepEveryRowInOrder(t *testing.T) {
	tbl := loadTable(t)
	verbs := []string{"row", "row", "row", "llm 1", "llm 1", "llm 2", "flush", "reset", "hold"}
	for seed := range uint64(400) {
		rng := rand.New(rand.NewPCG(seed, 0))
		card, producer := NewCard(50+rng.IntN(90)), &Producer{}
		var want, steps []string
		for i := range 60 {
			step := verbs[rng.IntN(len(verbs))]
			if step == "row" {
				row := fmt.Sprintf("r%02d%s", i, strings.Repeat("x", rng.IntN(30)))
				want = append(want, row)
				step += " " + row
			}
			steps = append(steps, step)
			tbl.play(t, card, producer, step)
		}
		tbl.play(t, card, producer, "flush")
		card.Cancel()
		var got []string
		for _, bubble := range card.Bubbles {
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
