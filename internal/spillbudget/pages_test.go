package spillbudget

import (
	"encoding/json"
	"os"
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
	FilePages []struct {
		Name, Raw, Redacted string
		MaxChars            int `json:"max_chars"`
		Pages               []string
	} `json:"file_pages"`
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

func TestPageAt(t *testing.T) {
	for _, c := range loadPagesTable(t).FilePages {
		t.Run(c.Name, func(t *testing.T) {
			start := 1
			for i, want := range c.Pages {
				got, ok := PageAt(c.Redacted, start, c.MaxChars, "/h/x.txt")
				if !ok || got != want {
					t.Fatalf("page %d = %q (ok=%v), want %q", i+1, got, ok, want)
				}
				start += c.MaxChars
			}
			if got, ok := PageAt(c.Redacted, start, c.MaxChars, "/h/x.txt"); ok {
				t.Fatalf("read past the end returned %q", got)
			}
		})
	}
}

// walk follows the markers the way the model does: page one from the
// result, then whatever call each marker names, until one says "End.".
func walk(t *testing.T, content string, firstMax, pageSize int) string {
	t.Helper()
	total := utf8.RuneCountInString(content)
	page, hasMore := FirstPage(content, firstMax)
	if !hasMore {
		return page
	}
	var got strings.Builder
	limit := firstMax
	text := WithMarker(page, PageMarker{1, utf8.RuneCountInString(page), total, "/h/cache/spillover/x.txt"})
	for {
		// The marker line never holds a raw newline, so it is the last line.
		i := strings.LastIndex(text, "\n")
		m, ok := ParsePageMarker(text[i+1:])
		if !ok {
			t.Fatalf("no marker on the last line of %q", text)
		}
		if n := utf8.RuneCountInString(text[:i]); n != m.End-m.Start+1 || n > limit {
			t.Fatalf("marker %v follows a page of %d characters, limit %d", m, n, limit)
		}
		if m.Start != utf8.RuneCountInString(got.String())+1 {
			t.Fatalf("page starts at %d after %d characters", m.Start, utf8.RuneCountInString(got.String()))
		}
		got.WriteString(text[:i])
		if !m.HasMore() {
			return got.String()
		}
		limit = pageSize
		if text, ok = PageAt(content, m.End+1, pageSize, m.Path); !ok {
			t.Fatalf("marker %v names a page that does not exist", m)
		}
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
