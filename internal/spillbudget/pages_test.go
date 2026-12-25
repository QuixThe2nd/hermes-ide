package spillbudget

import (
	"encoding/json"
	"maps"
	"os"
	"slices"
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
	FitPages []struct {
		Name, Content, Fitted string
		MaxChars              int `json:"max_chars"`
	} `json:"fit_pages"`
	FitTurns []struct {
		Name            string
		Results, Fitted []string
		MaxChars        int `json:"max_chars"`
	} `json:"fit_turns"`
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

func TestFitPage(t *testing.T) {
	for _, c := range loadPagesTable(t).FitPages {
		t.Run(c.Name, func(t *testing.T) {
			if got := FitPage(c.Content, c.MaxChars); got != c.Fitted {
				t.Fatalf("FitPage =\n%s\nwant\n%s", got, c.Fitted)
			}
		})
	}
}

func TestFitTurn(t *testing.T) {
	for _, c := range loadPagesTable(t).FitTurns {
		t.Run(c.Name, func(t *testing.T) {
			before := slices.Clone(c.Results)
			if got := FitTurn(c.Results, c.MaxChars); !slices.Equal(got, c.Fitted) {
				t.Fatalf("FitTurn =\n%s\nwant\n%s", strings.Join(got, "\n"), strings.Join(c.Fitted, "\n"))
			}
			if !slices.Equal(c.Results, before) {
				t.Fatal("FitTurn changed the results it was given")
			}
		})
	}
}

// Pages of several files read in the same turns stay inside the turn budget
// at every size, and each file is still read whole.
func TestFittedTurnsReachEveryCharacterOnce(t *testing.T) {
	files := map[string]string{
		"/h/prose":   strings.Repeat("plain words ", 900),
		"/h/escapes": strings.Repeat("\"\\\n\t\x1b€😀", 700),
		"/h/short":   strings.Repeat("tail\n", 90),
		"/h/one":     "x",
	}
	const pageSize = 4000
	for _, budget := range []int{1000, 4097, 9000} {
		read := map[string]string{}
		pending := []string{"/h/prose", "/h/escapes", "/h/short", "/h/one"}
		for len(pending) > 0 {
			var results []string
			for _, name := range pending {
				text, ok := PageAt(files[name], utf8.RuneCountInString(read[name])+1, pageSize, name)
				if !ok {
					t.Fatalf("budget %d: a marker in %s names a page that does not exist", budget, name)
				}
				results = append(results, `{"content": `+quote(text)+`, "path": `+quote(name)+`}`)
			}
			results = FitTurn(results, budget)
			if n := utf8.RuneCountInString(strings.Join(results, "")); n > budget {
				t.Fatalf("a turn of %d characters is over the budget of %d", n, budget)
			}
			var unfinished []string
			for i, name := range pending {
				p, ok := splitPageRead(results[i])
				if !ok || len(p.page) != p.marker.End-p.marker.Start+1 || p.marker.Path != name {
					t.Fatalf("marker %v does not describe the page of %s", p.marker, name)
				}
				read[name] += string(p.page)
				if p.marker.HasMore() {
					unfinished = append(unfinished, name)
				}
			}
			pending = unfinished
		}
		if !maps.Equal(read, files) {
			t.Fatalf("budget %d: walked text differs from the files", budget)
		}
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
