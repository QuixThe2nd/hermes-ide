package spillbudget

import (
	"encoding/json"
	"slices"
	"sort"
	"strings"
	"unicode/utf8"
)

// pageRead is a read_file character page taken apart. The tool message is
// head + quote(page + "\n" + marker) + tail.
type pageRead struct {
	head, tail string
	page       []rune
	marker     PageMarker
}

// splitPageRead takes a page result apart. The marker's Path is filled from
// the result's own "path" key when the marker is a last page and has none.
func splitPageRead(content string) (pageRead, bool) {
	var p pageRead
	var text, ownPath string
	dec := json.NewDecoder(strings.NewReader(content))
	if open, err := dec.Token(); err != nil || open != json.Delim('{') {
		return p, false
	}
	for dec.More() {
		key, err := dec.Token()
		if err != nil {
			return p, false
		}
		var raw json.RawMessage
		if dec.Decode(&raw) != nil {
			return p, false
		}
		switch key {
		case "content":
			if json.Unmarshal(raw, &text) != nil {
				return p, false
			}
			end := int(dec.InputOffset())
			p.head, p.tail = content[:end-len(raw)], content[end:]
		case "path":
			_ = json.Unmarshal(raw, &ownPath) // anything but a string is no path
		}
	}
	if _, err := dec.Token(); err != nil {
		return p, false
	}
	i := strings.LastIndex(text, "\n")
	if i < 0 {
		return p, false
	}
	var ok bool
	p.page = []rune(text[:i])
	p.marker, ok = ParsePageMarker(text[i+1:])
	if p.marker.Path == "" {
		p.marker.Path = ownPath
	}
	return p, ok
}

// FitPage shortens a character page so that the whole tool message, with its
// JSON escapes, marker and appended hints, holds at most maxChars characters.
// The marker is rewritten to match, so the call it names continues exactly
// where the shorter page stops. At least one character is always shown: an
// empty page would name its own offset as the next one.
//
// Anything that is not a page, and a last page that carries no path to name,
// is returned unchanged. So is a page so short that naming the next one takes
// more room than the cut saves.
func FitPage(content string, maxChars int) string {
	size := utf8.RuneCountInString(content)
	if size <= maxChars {
		return content
	}
	p, ok := splitPageRead(content)
	m := p.marker
	if !ok || m.Path == "" || len(p.page) < 2 || len(p.page) != m.End-m.Start+1 {
		return content
	}
	cut := func(n int) string {
		m.End = m.Start + n - 1
		return p.head + quote(WithMarker(string(p.page[:n]), m)) + p.tail
	}
	fits := sort.Search(len(p.page)-1, func(i int) bool {
		return utf8.RuneCountInString(cut(i+1)) > maxChars
	})
	if shorter := cut(max(1, fits)); utf8.RuneCountInString(shorter) < size {
		return shorter
	}
	return content
}

// FitTurn shortens the character pages among one turn's results until the
// turn holds at most maxChars characters. The pages share what the other
// results leave. The shortest go first, so room they do not need passes on
// to the longer ones.
func FitTurn(results []string, maxChars int) []string {
	fitted := slices.Clone(results)
	var pages []int
	for i, result := range results {
		if IsPageRead(result) {
			pages = append(pages, i)
		} else {
			maxChars -= utf8.RuneCountInString(result)
		}
	}
	slices.SortStableFunc(pages, func(a, b int) int {
		return utf8.RuneCountInString(results[a]) - utf8.RuneCountInString(results[b])
	})
	for done, i := range pages {
		fitted[i] = FitPage(results[i], maxChars/(len(pages)-done))
		maxChars -= utf8.RuneCountInString(fitted[i])
	}
	return fitted
}
