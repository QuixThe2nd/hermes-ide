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

type headerCase struct {
	Name     string  `json:"name"`
	Text     string  `json:"text"`
	Streamed bool    `json:"streamed"`
	RowCalls int     `json:"row_calls"`
	Mode     string  `json:"mode"`
	Grouping string  `json:"grouping"`
	Editable bool    `json:"editable"`
	Header   *string `json:"header"`
}

type table struct {
	Live      map[string]string `json:"live"`
	Scenarios []scenario        `json:"scenarios"`
	Headers   []headerCase      `json:"headers"`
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
	if len(tbl.Scenarios) == 0 || len(tbl.Headers) == 0 {
		t.Fatal("shared table is missing scenarios or header cases")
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
	headers  []string
}

type call struct {
	id      int
	attempt string
}

func (tbl table) newTurn(limit int) *turn {
	return &turn{tbl: tbl, card: NewCard(limit)}
}

func (tn *turn) isHeader(line string) bool {
	return slices.Contains(tn.headers, line)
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
	case "header":
		tn.headers = append(tn.headers, arg)
		tn.producer.Header()
		card.PlaceHeader(arg)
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
		if err := CheckBubble(bubble, tn.tbl.isLive, tn.isHeader); err != nil {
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
	verbs := []string{"row", "row", "row", "header", "llm 1", "llm 1", "llm 2", "served", "served", "flush", "reset", "hold"}
	switch verb := verbs[rng.IntN(len(verbs))]; {
	case verb == "row", verb == "header":
		return fmt.Sprintf("%s %c%02d%s", verb, verb[0], i, strings.Repeat("x", rng.IntN(30)))
	case verb == "served" && len(tn.calls) == 0:
		return "flush"
	case verb == "served":
		return fmt.Sprintf("served %d", 1+rng.IntN(len(tn.calls)))
	default:
		return verb
	}
}

// Any mix of rows, headers, calls, corrections, flushes and closes, at limits
// tight enough to split everywhere, keeps every bubble well formed (checked in
// play), shows every line exactly once, keeps lines in order and never parts a
// header from the first row of its batch when one bubble can hold both. When
// the platform starts to refuse edits at some point, as in half the turns, all
// but the last still holds. Half the turns end with rows no message shows yet.
func TestRandomTurnsKeepEveryLineInOrder(t *testing.T) {
	tbl := loadTable(t)
	pairs := 0
	for seed := range uint64(800) {
		rng := rand.New(rand.NewPCG(seed, 0))
		tn := tbl.newTurn(50 + rng.IntN(90))
		refuseAt := rng.IntN(120)
		var want, steps []string
		firstRow := map[string]string{}
		header := ""
		for i := range 60 {
			if i == refuseAt {
				steps = append(steps, "refuse")
				tn.play(t, "refuse")
			}
			step := tn.randomStep(rng, i)
			steps = append(steps, step)
			tn.play(t, step)
			switch verb, arg, _ := strings.Cut(step, " "); verb {
			case "row":
				want = append(want, arg)
				if header != "" {
					firstRow[header], header = arg, ""
				}
			case "header":
				want = append(want, arg)
				header = arg
			case "llm":
				header = ""
			}
		}
		if seed%2 == 0 {
			tn.play(t, "flush")
		}
		shown, writes := cloneBubbles(tn.card.Bubbles), tn.card.Writes
		tn.card.Cancel()
		if !tn.card.refused && tn.card.Writes > writes && reflect.DeepEqual(tn.card.Bubbles, shown) {
			t.Fatalf("seed %d: the end of the turn wrote what the card already shows\nsteps %q", seed, steps)
		}
		var got []string
		for _, bubble := range tn.card.Bubbles {
			for i, line := range bubble {
				if line == Gap || tbl.isLive(line) {
					continue
				}
				got = append(got, line)
				row, ok := firstRow[line]
				if !ok || tn.card.frozen || boxedLen([]string{line, row}) > tn.card.limit {
					continue
				}
				pairs++
				if i == len(bubble)-1 || bubble[i+1] != row {
					t.Fatalf("seed %d: header %q is not on top of %q\nsteps %q\nbubble %q", seed, line, row, steps, bubble)
				}
			}
		}
		if !slices.Equal(got, want) {
			t.Fatalf("seed %d: lines changed\nsteps %q\n got %q\nwant %q", seed, steps, got, want)
		}
	}
	if pairs == 0 {
		t.Fatal("no header ever got a row")
	}
}

// Taking the headers out of a turn leaves the same rows in the same bubbles
// after the same number of writes.
func TestHeadersCostNoWrite(t *testing.T) {
	tbl := loadTable(t)
	for seed := range uint64(200) {
		rng := rand.New(rand.NewPCG(seed, 2))
		with, without := tbl.newTurn(1<<20), tbl.newTurn(1<<20)
		var steps []string
		play := func(step string) {
			steps = append(steps, step)
			with.play(t, step)
			if !strings.HasPrefix(step, "header ") {
				without.play(t, step)
			}
		}
		for i := range 40 {
			step := with.randomStep(rng, i)
			if !strings.HasPrefix(step, "header ") {
				play(step)
				continue
			}
			// The way a response reaches the card: its call, its header, its rows.
			play("llm 1")
			play(step)
			play(fmt.Sprintf("row of %02d", i))
		}
		play("flush")
		with.card.Cancel()
		without.card.Cancel()
		rows := cloneBubbles(with.card.Bubbles)
		for i := range rows {
			rows[i] = slices.DeleteFunc(rows[i], with.isHeader)
		}
		if !reflect.DeepEqual(rows, without.card.Bubbles) {
			t.Fatalf("seed %d: rows differ\nsteps %q\n with %q\nwithout %q", seed, steps, rows, without.card.Bubbles)
		}
		if with.card.Writes != without.card.Writes {
			t.Fatalf("seed %d: %d writes with headers, %d without\nsteps %q", seed, with.card.Writes, without.card.Writes, steps)
		}
	}
}

func TestHeaderEligibility(t *testing.T) {
	for _, tc := range loadTable(t).Headers {
		t.Run(tc.Name, func(t *testing.T) {
			surface := Surface{Mode: tc.Mode, Grouping: tc.Grouping, Editable: tc.Editable}
			got, ok := surface.Header(Response{Text: tc.Text, Streamed: tc.Streamed, RowCalls: tc.RowCalls})
			if ok != (tc.Header != nil) || ok && got != *tc.Header {
				t.Errorf("got %q, %v", got, ok)
			}
		})
	}
}

// The limit counts characters, not bytes, and its last character still fits.
func TestHeaderLimitCountsCharacters(t *testing.T) {
	card := Surface{Mode: "describe", Grouping: "accumulate", Editable: true}
	for _, char := range []string{"a", "é", "漢", "🔎"} {
		fits := strings.Repeat(char, HeaderLimit)
		if got, ok := card.Header(Response{Text: fits, RowCalls: 2}); !ok || got != fits {
			t.Errorf("%d × %s rejected", HeaderLimit, char)
		}
		if _, ok := card.Header(Response{Text: fits + char, RowCalls: 2}); ok {
			t.Errorf("%d × %s accepted", HeaderLimit+1, char)
		}
	}
}

// A header is its own line for good: neither a repeat of the row before it nor
// one of the row after it may write a counter on it.
func TestRepeatNeverRewritesAHeader(t *testing.T) {
	var b Buffer
	b.PlaceRow("a")
	b.PlaceHeader("head")
	b.CountRepeat("a", 1)
	if want := []string{"a (×2)"}; !slices.Equal(b.Rows, want) {
		t.Errorf("header waiting for its row: got %q, want %q", b.Rows, want)
	}
	b.PlaceLive("live", 1) // the batch drew no row
	b.CountRepeat("a", 2)
	if want := []string{"a (×2)", Gap, "head", Gap, "a (×3)"}; !slices.Equal(b.Rows, want) {
		t.Errorf("header without rows: got %q, want %q", b.Rows, want)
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

// A header that would end its bubble moves with its first row at every limit
// where the two fit together, and the gap above it disappears.
func TestSplitMovesAHeaderWithItsFirstRow(t *testing.T) {
	lines := []string{"aaaaaaaa", Gap, "head", "bbbb", "live"}
	pair := boxCost + len("head\nbbbb")
	for limit := pair; limit < boxCost+len("aaaaaaaa\n\nhead\nbbbb"); limit++ {
		want := [][]string{{"aaaaaaaa"}, {"head", "bbbb"}, {"live"}}
		if limit >= pair+len("\nlive") {
			want = [][]string{{"aaaaaaaa"}, {"head", "bbbb", "live"}}
		}
		if got := Split(lines, limit, 2); !reflect.DeepEqual(got, want) {
			t.Errorf("limit %d: got %q, want %q", limit, got, want)
		}
	}
	want := [][]string{{"aaaaaaaa"}, {"head"}, {"bbbb"}, {"live"}}
	if got := Split(lines, pair-1, 2); !reflect.DeepEqual(got, want) {
		t.Errorf("a pair that fits no bubble: got %q, want %q", got, want)
	}
}

func TestCheckBubbleRejectsEveryBrokenShape(t *testing.T) {
	isLive := func(line string) bool { return line == "live" }
	isHeader := func(line string) bool { return line == "head" }
	for name, lines := range map[string][]string{
		"empty":             {},
		"leading blank":     {Gap, "a"},
		"trailing blank":    {"a", Gap},
		"doubled blank":     {"a", Gap, Gap, "b"},
		"live not last":     {"a", "live", "b"},
		"two live lines":    {"live", "live"},
		"blank above live":  {"a", Gap, "live"},
		"header mid batch":  {"a", "head", "b"},
		"header last":       {"a", "head"},
		"two header lines":  {"head", "head", "a"},
		"header under live": {"live", "head"},
	} {
		if CheckBubble(lines, isLive, isHeader) == nil {
			t.Errorf("%s accepted: %q", name, lines)
		}
	}
	for _, lines := range [][]string{
		{"a", Gap, "b", "live"},
		{"head", "a", "b", Gap, "head", "c", "live"},
	} {
		if err := CheckBubble(lines, isLive, isHeader); err != nil {
			t.Errorf("valid bubble rejected: %v: %q", err, lines)
		}
	}
}
