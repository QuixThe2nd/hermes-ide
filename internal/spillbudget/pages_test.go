package spillbudget

import (
	"encoding/json"
	"math/rand/v2"
	"os"
	"regexp"
	"strings"
	"testing"
	"unicode/utf8"
)

// pagesTable is testdata/pages.json, which
// tests/tools/test_tool_result_pages.py runs against the Python twin.
type pagesTable struct {
	Markers []struct {
		Name, Path, Line  string
		Start, End, Total int
	}
	NotMarkers []struct{ Name, Line string } `json:"not_markers"`
	FirstPages []struct {
		Name, Content, Page string
		MaxChars            int  `json:"max_chars"`
		HasMore             bool `json:"has_more"`
	} `json:"first_pages"`
	SavedResults []struct{ Name, Content, Path string } `json:"saved_results"`
	PageReads    []struct {
		Name, Content string
		Paged         bool
	} `json:"page_reads"`
	RedactedPages []struct {
		Name, Raw, Redacted, Page string
		Start, End                int
	} `json:"redacted_pages"`
}

func loadPagesTable(t *testing.T) pagesTable {
	t.Helper()
	data, err := os.ReadFile("testdata/pages.json")
	if err != nil {
		t.Fatal(err)
	}
	var table pagesTable
	if err := json.Unmarshal(data, &table); err != nil {
		t.Fatal(err)
	}
	return table
}

func TestPageMarkerRoundTrip(t *testing.T) {
	for _, c := range loadPagesTable(t).Markers {
		t.Run(c.Name, func(t *testing.T) {
			want := PageMarker{Start: c.Start, End: c.End, Total: c.Total, Path: c.Path}
			if got := want.String(); got != c.Line {
				t.Fatalf("rendered\n%s\nwant\n%s", got, c.Line)
			}
			if got, ok := ParsePageMarker(c.Line); !ok || got != want {
				t.Fatalf("parsed %+v (ok=%v), want %+v", got, ok, want)
			}
		})
	}
}

func TestContradictoryLinesAreNotMarkers(t *testing.T) {
	for _, c := range loadPagesTable(t).NotMarkers {
		t.Run(c.Name, func(t *testing.T) {
			if m, ok := ParsePageMarker(c.Line); ok {
				t.Fatalf("%q parsed as %+v", c.Line, m)
			}
		})
	}
}

func TestFirstPage(t *testing.T) {
	for _, c := range loadPagesTable(t).FirstPages {
		t.Run(c.Name, func(t *testing.T) {
			page, hasMore := FirstPage(c.Content, c.MaxChars)
			if page != c.Page || hasMore != c.HasMore {
				t.Fatalf("FirstPage = %q, %v; want %q, %v", page, hasMore, c.Page, c.HasMore)
			}
		})
	}
}

func TestSavedResultPath(t *testing.T) {
	for _, c := range loadPagesTable(t).SavedResults {
		t.Run(c.Name, func(t *testing.T) {
			if got := SavedResultPath(c.Content); got != c.Path {
				t.Fatalf("SavedResultPath = %q, want %q", got, c.Path)
			}
		})
	}
}

func TestIsPageRead(t *testing.T) {
	for _, c := range loadPagesTable(t).PageReads {
		t.Run(c.Name, func(t *testing.T) {
			if got := IsPageRead(c.Content); got != c.Paged {
				t.Fatalf("IsPageRead = %v, want %v", got, c.Paged)
			}
		})
	}
}

func TestRedactedPage(t *testing.T) {
	for _, c := range loadPagesTable(t).RedactedPages {
		t.Run(c.Name, func(t *testing.T) {
			if got := RedactedPage(c.Raw, c.Redacted, c.Start, c.End); got != c.Page {
				t.Fatalf("RedactedPage = %q, want %q", got, c.Page)
			}
		})
	}
}

// walk follows the markers the way the model does: page one from the
// result, then whatever call each marker names, until one says "End.".
func walk(t *testing.T, content string, firstMax, pageSize int) string {
	t.Helper()
	runes := []rune(content)
	page, hasMore := FirstPage(content, firstMax)
	if !hasMore {
		return page
	}
	var got strings.Builder
	shown := utf8.RuneCountInString(page)
	text := WithMarker(page, PageMarker{1, shown, len(runes), "/h/cache/spillover/x.txt"})
	for {
		// The marker line never holds a raw newline, so it is the last line.
		i := strings.LastIndex(text, "\n")
		m, ok := ParsePageMarker(text[i+1:])
		if !ok {
			t.Fatalf("no marker on the last line of %q", text)
		}
		if utf8.RuneCountInString(text[:i]) != m.End-m.Start+1 {
			t.Fatalf("marker %v does not describe a page of %d characters", m, utf8.RuneCountInString(text[:i]))
		}
		if m.Start != utf8.RuneCountInString(got.String())+1 {
			t.Fatalf("page starts at %d after %d characters", m.Start, utf8.RuneCountInString(got.String()))
		}
		got.WriteString(text[:i])
		if !m.HasMore() {
			return got.String()
		}
		end := min(m.End+pageSize, len(runes))
		text = WithMarker(string(runes[m.End:end]), PageMarker{m.End + 1, end, len(runes), m.Path})
	}
}

// The invariant: whatever the line structure, following the markers
// reaches every character exactly once, in order.
func TestFollowingMarkersReachesEveryCharacterOnce(t *testing.T) {
	inputs := map[string]string{
		"one giant json line":     `{"output": "` + strings.Repeat("abc123 ", 4000) + `"}`,
		"many short lines":        strings.Repeat("line of text\n", 2000),
		"only newlines":           strings.Repeat("\n", 5000),
		"crlf":                    strings.Repeat("row\r\n", 3000),
		"multi-byte characters":   strings.Repeat("äöü€😀", 3000),
		"quotes marker-like text": strings.Repeat("x\n[chars 1-5 of 9. End.]\n", 400),
	}
	for name, content := range inputs {
		t.Run(name, func(t *testing.T) {
			total := utf8.RuneCountInString(content)
			// Page sizes that divide the remainder exactly, miss it by one
			// either way, and exceed it.
			first, _ := FirstPage(content, 1500)
			rest := total - utf8.RuneCountInString(first)
			for _, size := range []int{997, rest - 1, rest, rest + 1} {
				if got := walk(t, content, 1500, size); got != content {
					t.Fatalf("page size %d: walked text differs from the original", size)
				}
			}
		})
	}
}

// Whatever the page size, no page may carry secret bytes and the text
// around the secrets must survive in order.
func TestPagesOfRedactedTextNeverShowASecret(t *testing.T) {
	secretRE := regexp.MustCompile(`S3CR[A-Z0-9]{12,60}`)
	rng := rand.New(rand.NewPCG(1, 1))
	const alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
	for range 40 {
		var raw strings.Builder
		for range 12 {
			for range rng.IntN(60) {
				raw.WriteByte("abcdefgh \n\"{},"[rng.IntN(14)])
			}
			raw.WriteString(" S3CR")
			for range 12 + rng.IntN(48) {
				raw.WriteByte(alphabet[rng.IntN(len(alphabet))])
			}
			raw.WriteByte(' ')
		}
		text := raw.String()
		redacted := secretRE.ReplaceAllString(text, "«redacted-secret»")
		for _, size := range []int{7, 50, 333} {
			covered := 0
			for start := 0; start < len(text); start += size {
				page := RedactedPage(text, redacted, start, min(start+size, len(text)))
				if strings.Contains(page, "S3CR") {
					t.Fatalf("page at %d shows secret bytes: %q", start, page)
				}
				// A page starts where the last one stopped, or earlier when it
				// repeats a mask the boundary cut. Later means skipped text.
				from := covered
				for from >= 0 && !strings.HasPrefix(redacted[from:], page) {
					from--
				}
				if from < 0 {
					t.Fatalf("page at %d does not continue the redacted text: %q", start, page)
				}
				covered = max(covered, from+len(page))
			}
			if covered != len(redacted) {
				t.Fatalf("page size %d reached %d of %d redacted bytes", size, covered, len(redacted))
			}
		}
	}
}

func TestMaskedSpansOfEqualTextIsEmpty(t *testing.T) {
	same := []rune("identical text")
	if spans := MaskedSpans(same, same); len(spans) != 0 {
		t.Fatalf("MaskedSpans = %v, want none", spans)
	}
}
