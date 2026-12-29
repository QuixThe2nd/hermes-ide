package ctxmode

import (
	"fmt"
	"os"
	"regexp"
	"strings"
	"testing"
)

func TestStoreAddSearchStats(t *testing.T) {
	store, err := OpenStore(t.TempDir(), "session/one")
	if err != nil {
		t.Fatalf("OpenStore: %v", err)
	}
	text := "alpha\nbuild TIMEOUT happened\nomega\n"
	src, err := store.Add("terminal", "build timeout", text)
	if err != nil {
		t.Fatalf("Add: %v", err)
	}
	if !regexp.MustCompile(`^s-[0-9a-f]{6}$`).MatchString(src.ID) {
		t.Fatalf("source id %q is not s-<6 hex>", src.ID)
	}
	if src.Tool != "terminal" || src.Intent != "build timeout" || src.Bytes != len(text) {
		t.Fatalf("unexpected source: %+v", src)
	}

	hits, err := store.Search([]string{"timeout"}, "", 8)
	if err != nil {
		t.Fatalf("Search: %v", err)
	}
	if len(hits) != 1 {
		t.Fatalf("got %d hits, want 1", len(hits))
	}
	hit := hits[0]
	if hit.Source != src.ID || hit.Tool != "terminal" {
		t.Fatalf("unexpected hit identity: %+v", hit)
	}
	if hit.StartLine != 1 || hit.EndLine != 3 {
		t.Fatalf("hit line range = %d-%d, want 1-3", hit.StartLine, hit.EndLine)
	}
	if !strings.Contains(hit.Text, "TIMEOUT") || hit.Score <= 0 {
		t.Fatalf("unexpected hit: %+v", hit)
	}

	stats, err := store.Stats()
	if err != nil {
		t.Fatalf("Stats: %v", err)
	}
	if stats.Sources != 1 {
		t.Fatalf("Sources = %d", stats.Sources)
	}
	if stats.Stored != int64(len(text)) {
		t.Fatalf("Stored = %d, want %d", stats.Stored, len(text))
	}
	if stats.Returned <= 0 || stats.Returned > stats.Stored {
		t.Fatalf("Returned = %d (stored %d)", stats.Returned, stats.Stored)
	}
	if stats.Session != "session/one" {
		t.Fatalf("Session = %q", stats.Session)
	}
}

func TestHitLineStartsAtMatchingLine(t *testing.T) {
	store, err := OpenStore(t.TempDir(), "snippet")
	if err != nil {
		t.Fatalf("OpenStore: %v", err)
	}
	const markerLine = 207
	var text strings.Builder
	for i := 1; i <= 300; i++ {
		if i == markerLine {
			fmt.Fprintf(&text, "%03d: zebraquux worker timed out\n", i)
			continue
		}
		fmt.Fprintf(&text, "%03d: routine output %s\n", i, strings.Repeat("x", 60))
	}
	src, err := store.Add("terminal", "worker", text.String())
	if err != nil {
		t.Fatalf("Add: %v", err)
	}
	hits, err := store.Search([]string{"zebraquux"}, "", 1)
	if err != nil {
		t.Fatalf("Search: %v", err)
	}
	if len(hits) != 1 {
		t.Fatalf("got %d hits, want 1", len(hits))
	}
	hit := hits[0]
	if hit.StartLine == markerLine {
		t.Fatalf("test premise: the word must sit inside a chunk, not on its first line (%d)", hit.StartLine)
	}
	// The premise that made the old output useless: the word is past the
	// chunk's opening 400 bytes, so an excerpt taken from the chunk start
	// never shows what matched.
	if opening := oneLine(hit.Text, HitTextLimit); strings.Contains(opening, "zebraquux") {
		t.Fatalf("test premise: word already visible in the chunk opening %q", opening)
	}

	line := hit.Line(Terms("zebraquux"), HitTextLimit)
	header := fmt.Sprintf("[%s terminal lines %d-%d] ", src.ID, hit.StartLine, hit.EndLine)
	if !strings.HasPrefix(line, header) {
		t.Fatalf("hit line %q does not start with %q", line, header)
	}
	if !strings.Contains(line, "zebraquux") {
		t.Fatalf("hit line does not show the matched word: %q", line)
	}
	if strings.Contains(line, "\n") {
		t.Fatalf("hit line spans multiple lines: %q", line)
	}
}

func TestSnippetFallbackAndCaseInsensitiveMatch(t *testing.T) {
	text := "opening line\nALPHA: second line\nthird line\n"
	cases := []struct {
		name  string
		terms []string
		want  string
	}{
		{"matching line wins, case-insensitive", []string{"alpha"}, "ALPHA: second line third line"},
		{"no line holds the term", []string{"connect"}, "opening line ALPHA: second line third line"},
		{"no terms", nil, "opening line ALPHA: second line third line"},
	}
	for _, tc := range cases {
		if got := Snippet(text, tc.terms, HitTextLimit); got != tc.want {
			t.Fatalf("%s: Snippet = %q, want %q", tc.name, got, tc.want)
		}
	}
}

func TestStoreSearchUnknownTerm(t *testing.T) {
	store, err := OpenStore(t.TempDir(), "empty-search")
	if err != nil {
		t.Fatalf("OpenStore: %v", err)
	}
	if _, err := store.Add("terminal", "build", "all quiet\n"); err != nil {
		t.Fatalf("Add: %v", err)
	}
	hits, err := store.Search([]string{"kubernetes"}, "", 8)
	if err != nil {
		t.Fatalf("Search: %v", err)
	}
	if len(hits) != 0 {
		t.Fatalf("got %d hits, want 0", len(hits))
	}
}

func TestStoreRetentionPrunesOldest(t *testing.T) {
	store, err := OpenStore(t.TempDir(), "retention")
	if err != nil {
		t.Fatalf("OpenStore: %v", err)
	}
	var first, last Source
	for i := 0; i <= maxSources+4; i++ {
		src, err := store.Add("terminal", "filler", fmt.Sprintf("entry %03d alpha\n", i))
		if err != nil {
			t.Fatalf("Add %d: %v", i, err)
		}
		if i == 0 {
			first = src
		}
		last = src
	}
	stats, err := store.Stats()
	if err != nil {
		t.Fatalf("Stats: %v", err)
	}
	if stats.Sources != maxSources {
		t.Fatalf("Sources = %d, want %d", stats.Sources, maxSources)
	}
	if _, err := os.Stat(store.sourcePath(first.ID)); !os.IsNotExist(err) {
		t.Fatalf("oldest source %s still on disk (err=%v)", first.ID, err)
	}
	hits, err := store.Search([]string{"204"}, "", 1)
	if err != nil {
		t.Fatalf("Search: %v", err)
	}
	if len(hits) != 1 || hits[0].Source != last.ID {
		t.Fatalf("newest source not first hit: %+v", hits)
	}
}

func TestStoreSeparatesSanitizedSessionCollisions(t *testing.T) {
	base := t.TempDir()
	first, err := OpenStore(base, "team/a")
	if err != nil {
		t.Fatalf("OpenStore team/a: %v", err)
	}
	second, err := OpenStore(base, "team-a")
	if err != nil {
		t.Fatalf("OpenStore team-a: %v", err)
	}
	if first.dir == second.dir {
		t.Fatalf("two raw sessions share directory %s", first.dir)
	}
	reopened, err := OpenStore(base, "team/a")
	if err != nil {
		t.Fatalf("reopen team/a: %v", err)
	}
	if reopened.dir != first.dir {
		t.Fatalf("reopened session moved: %s != %s", reopened.dir, first.dir)
	}
	stats, err := second.Stats()
	if err != nil {
		t.Fatalf("Stats: %v", err)
	}
	if stats.Session != "team-a" {
		t.Fatalf("Session = %q", stats.Session)
	}
}

func TestStoreStatsEmptySession(t *testing.T) {
	store, err := OpenStore(t.TempDir(), "fresh")
	if err != nil {
		t.Fatalf("OpenStore: %v", err)
	}
	stats, err := store.Stats()
	if err != nil {
		t.Fatalf("Stats: %v", err)
	}
	if stats.Sources != 0 || stats.Stored != 0 || stats.Returned != 0 {
		t.Fatalf("unexpected stats: %+v", stats)
	}
}

func TestSanitizeSession(t *testing.T) {
	cases := map[string]string{
		"plain":        "plain",
		"team/a":       "team-a",
		"../../escape": "escape",
		"..":           "session",
		"":             "session",
	}
	for raw, want := range cases {
		if got := sanitizeSession(raw); got != want {
			t.Fatalf("sanitizeSession(%q) = %q, want %q", raw, got, want)
		}
	}
}
