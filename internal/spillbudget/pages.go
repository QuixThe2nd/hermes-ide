package spillbudget

import (
	"bytes"
	"encoding/json"
	"path"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"unicode/utf8"
)

// Page contract for an oversized tool result (twin of
// tools/tool_result_pages.py; testdata/pages.json is run by both sides):
//
//   - The model sees the raw page, one "\n", then one marker line. The
//     marker names the 1-indexed inclusive character range shown, the
//     total, and either the exact call for the next page or "End.".
//   - Offsets count Unicode code points of the saved text, like Python
//     len(). Newlines are never translated or used as page units.
//   - The next offset is always End+1, so following the markers reaches
//     every character exactly once, in order.
//   - Redaction never moves an offset. Pages are cut in raw coordinates
//     and mapped onto the redacted text; a secret cut by a page boundary
//     shows its mask on both pages and its bytes on neither.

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
	return head + "Next page: read_file(path=" + quotePath(m.Path) +
		", char_offset=" + strconv.Itoa(m.End+1) + ")]"
}

// quotePath quotes like json.dumps(path, ensure_ascii=False), so a path
// holding quotes or backslashes still yields a call that parses.
func quotePath(p string) string {
	var buf bytes.Buffer
	enc := json.NewEncoder(&buf)
	enc.SetEscapeHTML(false)
	// Encoding a string cannot fail: invalid UTF-8 becomes U+FFFD.
	_ = enc.Encode(p)
	return strings.TrimSuffix(buf.String(), "\n")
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

// untrustedOpen starts the block agent/tool_dispatch_helpers.py puts
// around externally sourced results; its preamble ends at the first blank
// line and the wrapped result starts right after it.
const untrustedOpen = `<untrusted_tool_result source="`

// savedDirs are the only directories a saved result is written to:
// $HERMES_HOME/cache/spillover and <sandbox tmp>/hermes-results.
var savedDirs = map[string]bool{"spillover": true, "hermes-results": true}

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
		if !ok || m.Start != 1 || !m.HasMore() || !savedDirs[path.Base(path.Dir(m.Path))] {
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
	var result struct {
		Content string `json:"content"`
	}
	if json.NewDecoder(strings.NewReader(content)).Decode(&result) != nil {
		return false
	}
	i := strings.LastIndex(result.Content, "\n")
	if i < 0 {
		return false
	}
	_, ok := ParsePageMarker(result.Content[i+1:])
	return ok
}

// Span is a stretch of raw text that redaction replaced: raw[RawStart:RawEnd]
// became redacted[RedStart:RedEnd]. Text outside spans is identical.
type Span struct {
	RawStart, RawEnd, RedStart, RedEnd int
}

// syncChars is how much text must agree before two texts count as back in
// step after a mask. Masks closer together than this merge into one span,
// which only repeats the text between them when a page is cut there.
const syncChars = 16

// MaskedSpans aligns raw text with its redacted form. After a mismatch it
// takes the nearest point (fewest characters skipped on both sides) where
// syncChars characters agree again. It is linear apart from that search,
// unlike a general diff, which is quadratic on one giant JSON line.
func MaskedSpans(raw, redacted []rune) []Span {
	var spans []Span
	i, j := 0, 0
	for {
		for i < len(raw) && j < len(redacted) && raw[i] == redacted[j] {
			i, j = i+1, j+1
		}
		if i == len(raw) && j == len(redacted) {
			return spans
		}
		// Skipping both tails always aligns, so there is always an answer.
		rawSkip, redSkip := len(raw)-i, len(redacted)-j
		for skip := 0; skip < min(len(redacted)-j, rawSkip+redSkip); skip++ {
			anchor := redacted[j+skip : min(j+skip+syncChars, len(redacted))]
			at := -1
			if len(anchor) == syncChars {
				at = indexRunes(raw[i:min(len(raw), i+rawSkip+redSkip-skip+syncChars)], anchor)
			} else if tail := len(raw) - len(anchor); tail >= i && slices.Equal(raw[tail:], anchor) {
				at = tail - i
			}
			if at >= 0 && at+skip < rawSkip+redSkip {
				rawSkip, redSkip = at, skip
			}
		}
		spans = append(spans, Span{i, i + rawSkip, j, j + redSkip})
		i, j = i+rawSkip, j+redSkip
	}
}

func indexRunes(text, want []rune) int {
	for i := range max(0, len(text)-len(want)+1) {
		if slices.Equal(text[i:i+len(want)], want) {
			return i
		}
	}
	return -1
}

// RedactedPage returns the redacted text for raw[start:end] (0-indexed,
// end exclusive). The result is always a slice of the redacted text, so
// no alignment can expose raw bytes. A boundary inside a span widens to
// the whole mask.
func RedactedPage(raw, redacted string, start, end int) string {
	rawRunes, redRunes := []rune(raw), []rune(redacted)
	from, shift := start, 0
	for _, s := range MaskedSpans(rawRunes, redRunes) {
		if s.RawEnd <= start {
			from = start + s.RedEnd - s.RawEnd
		} else if s.RawStart < start {
			from = s.RedStart
		}
		if s.RawEnd < end {
			shift = s.RedEnd - s.RawEnd
		} else if s.RawStart < end {
			return string(redRunes[from:s.RedEnd])
		}
	}
	return string(redRunes[from : end+shift])
}
