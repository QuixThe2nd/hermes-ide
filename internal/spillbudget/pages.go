package spillbudget

import (
	"encoding/json"
	"fmt"
	"path"
	"regexp"
	"strconv"
	"strings"
	"unicode/utf8"
)

// Page contract for an oversized tool result (twin of
// tools/tool_result_pages.py; testdata/pages.json is run by both sides):
//
//   - The model sees the page, one "\n", then one marker line. The marker
//     names the 1-indexed inclusive character range shown, the total, and
//     either the exact call for the next page or "End.".
//   - Pages are cut from the redacted text of the whole file. The saved
//     file stays unredacted, and page one of a saved result is cut from
//     the same redacted text that later reads of the file use.
//   - Offsets and totals count Unicode code points of that redacted text,
//     like Python len(). Newlines are never translated or used as page
//     units.
//   - The next offset is always End+1, so following the markers reaches
//     every character exactly once, in order.
//   - A mask cut by a page boundary continues on the next page, like any
//     other text, so no page exceeds its configured size.
//   - A read_file page is shortened, never saved, when it is over the
//     calling model's per-result size or the turn is over its budget
//     (fit.go). Its marker is rewritten to match the text left.

// PageMarker is the one line that follows a page.
type PageMarker struct {
	Start, End, Total int
	// Path is the saved file. It is empty in a parsed last-page marker,
	// which advertises no further call.
	Path string
}

// HasMore reports whether characters remain after this page.
func (m PageMarker) HasMore() bool { return m.End < m.Total }

// String renders the marker line, without a surrounding newline.
func (m PageMarker) String() string {
	head := "[chars " + comma(m.Start) + "-" + comma(m.End) + " of " + comma(m.Total) + ". "
	if !m.HasMore() {
		return head + "End.]"
	}
	return head + "Next page: read_file(path=" + quote(m.Path) +
		", char_offset=" + strconv.Itoa(m.End+1) + ")]"
}

// quote renders s like json.dumps(s, ensure_ascii=False), which is what the
// runtime sends. encoding/json also escapes U+2028 and U+2029, which would
// name a different path and make a result measure longer than it is.
func quote(s string) string {
	var out strings.Builder
	out.WriteByte('"')
	for _, r := range s {
		if short := strings.IndexRune("\"\\\n\r\t\b\f", r); short >= 0 {
			out.WriteByte('\\')
			out.WriteByte(`"\nrtbf`[short])
		} else if r < 0x20 {
			fmt.Fprintf(&out, `\u%04x`, r)
		} else {
			out.WriteRune(r)
		}
	}
	out.WriteByte('"')
	return out.String()
}

// comma groups digits in threes, like Python's f"{n:,}".
func comma(n int) string {
	s := strconv.Itoa(n)
	for i := len(s) - 3; i > 0; i -= 3 {
		s = s[:i] + "," + s[i:]
	}
	return s
}

const markerPattern = `\[chars ([\d,]+)-([\d,]+) of ([\d,]+)\. ` +
	`(?:End\.|Next page: read_file\(path=("(?:[^"\\\n]|\\.)*"), char_offset=(\d+)\))\]`

var (
	markerLineRE  = regexp.MustCompile(`^` + markerPattern + `$`)
	markerAfterRE = regexp.MustCompile(`\n` + markerPattern)
)

// ParsePageMarker reads a whole marker line. It rejects a line whose
// numbers contradict each other, which is what separates a marker from
// prose that merely looks like one.
func ParsePageMarker(line string) (PageMarker, bool) {
	groups := markerLineRE.FindStringSubmatch(line)
	if groups == nil {
		return PageMarker{}, false
	}
	return markerFromGroups(groups)
}

func markerFromGroups(groups []string) (PageMarker, bool) {
	var m PageMarker
	for i, dst := range []*int{&m.Start, &m.End, &m.Total} {
		n, err := strconv.Atoi(strings.ReplaceAll(groups[i+1], ",", ""))
		if err != nil {
			return PageMarker{}, false
		}
		*dst = n
	}
	if m.Start < 1 || m.End < m.Start || m.End > m.Total {
		return PageMarker{}, false
	}
	if groups[4] == "" {
		return m, !m.HasMore()
	}
	next, err := strconv.Atoi(groups[5])
	if err != nil || next != m.End+1 || !m.HasMore() {
		return PageMarker{}, false
	}
	if json.Unmarshal([]byte(groups[4]), &m.Path) != nil {
		return PageMarker{}, false
	}
	return m, true
}

// FirstPage cuts page one of an oversized result: at most maxChars
// characters, ending after the last newline when that newline lies past
// the halfway point. hasMore is false when the content already fits, and
// then no marker may be added: there is no next page to advertise.
func FirstPage(content string, maxChars int) (page string, hasMore bool) {
	runes := []rune(content)
	if len(runes) <= maxChars {
		return content, false
	}
	cut := maxChars
	for i := maxChars - 1; i > maxChars/2; i-- {
		if runes[i] == '\n' {
			cut = i + 1
			break
		}
	}
	return string(runes[:cut]), true
}

// WithMarker joins a page and its marker with exactly one newline, so the
// range length alone recovers the page even when the page itself ends in
// a newline.
func WithMarker(page string, m PageMarker) string {
	return page + "\n" + m.String()
}

// PageAt cuts the page of redacted text that starts at the 1-indexed
// character start and holds at most maxChars characters, and joins its
// marker. ok is false when no character is there to show.
func PageAt(redacted string, start, maxChars int, path string) (text string, ok bool) {
	total := utf8.RuneCountInString(redacted)
	if start < 1 || start > total || maxChars < 1 {
		return "", false
	}
	end := min(start-1+maxChars, total)
	from, to, seen := 0, len(redacted), 0
	for i := range redacted {
		if seen == start-1 {
			from = i
		}
		if seen == end {
			to = i
			break
		}
		seen++
	}
	return WithMarker(redacted[from:to], PageMarker{start, end, total, path}), true
}

// untrustedOpen starts the block agent/tool_dispatch_helpers.py puts
// around externally sourced results; its preamble ends at the first blank
// line and the wrapped result starts right after it.
const untrustedOpen = `<untrusted_tool_result source="`

// inSavedDir reports whether p sits in a directory a saved result is
// written to: $HERMES_HOME/cache/spillover or <sandbox tmp>/hermes-results.
// A Windows host writes the first with backslashes.
func inSavedDir(p string) bool {
	dir := path.Base(path.Dir(strings.ReplaceAll(p, `\`, "/")))
	return dir == "spillover" || dir == "hermes-results"
}

// legacyBlockRE matches page one as it was stored before character pages.
// Conversations keep that form, and it is never rewritten. It is anchored
// because the tag alone also appears in ordinary output, such as a search
// over stored conversations.
var legacyBlockRE = regexp.MustCompile(`\A(?:<untrusted_tool_result source="(?:.+\n)+\n)?` +
	"<persisted-output>\nThis tool result was too large .+\nFull output saved to: (.+)")

// SavedResultPath returns the saved file behind page one of an oversized
// result, or "". A match needs the marker at the exact position its own
// range implies and a path in a saved-result directory; output that only
// quotes a marker fails that. Text after the marker (directory hints, the
// closing wrapper) is allowed. The legacy block carries its own path.
func SavedResultPath(content string) string {
	if legacy := legacyBlockRE.FindStringSubmatch(content); legacy != nil {
		return strings.TrimSpace(legacy[1])
	}
	// The page starts the content, or follows the untrusted preamble when
	// the result was saved before it was wrapped. The turn budget saves
	// after wrapping, and then the wrapper is part of the page.
	starts := []int{0}
	if strings.HasPrefix(content, untrustedOpen) {
		if i := strings.Index(content, "\n\n"); i >= 0 {
			starts = append(starts, i+2)
		}
	}
	for _, loc := range markerAfterRE.FindAllStringSubmatchIndex(content, -1) {
		groups := make([]string, len(loc)/2)
		for g := range groups {
			if loc[2*g] >= 0 {
				groups[g] = content[loc[2*g]:loc[2*g+1]]
			}
		}
		m, ok := markerFromGroups(groups)
		if !ok || m.Start != 1 || !m.HasMore() || !inSavedDir(m.Path) {
			continue
		}
		for _, start := range starts {
			if start <= loc[0] && utf8.RuneCountInString(content[start:loc[0]]) == m.End {
				return m.Path
			}
		}
	}
	return ""
}

// IsPageRead reports whether content is a read_file character page: a JSON
// object whose "content" ends in a marker line. Such a result is already
// bounded and names its own next page, so the turn budget must not save it
// again. Trailing text after the object (directory hints) is allowed.
// Ordinary read_file lines carry an "N|" prefix and cannot match.
func IsPageRead(content string) bool {
	_, ok := splitPageRead(content)
	return ok
}
