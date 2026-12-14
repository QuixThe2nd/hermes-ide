// Package ctxmode keeps oversized tool results out of the model's context.
//
// Why: a single `terminal` dump or a `read_file` over a huge log can eat a
// large share of the context window on one turn. That pushes the conversation
// toward compression, which rewrites history and invalidates the prompt cache
// for every later turn. The fix is not to hide the result — the model usually
// needs the beginning, the end, the failure lines, and the few blocks that
// answer *this* question. Cut keeps those, grows its own selection until the
// budget is actually used, names the stored source, and lets ctx_search return
// the omitted lines on demand.
//
// The package is pure computation (Cut, Split, Terms, Score) plus a small
// per-session file store (store.go). cmd/ctxmode is the only bridge the Python
// plugin talks to; every failure on that side degrades to the untouched tool
// result.
package ctxmode

import (
	"fmt"
	"sort"
	"strconv"
	"strings"
)

// DefaultBudget is the byte budget a tool result may occupy before it is cut.
// 16 KiB is roughly 4k tokens: large enough for a stack trace or a focused
// grep, small enough that a few of them fit beside a real conversation.
const DefaultBudget = 16384

const (
	headShare      = 30 // % of the budget kept from the start, whole chunks
	tailShare      = 25 // % of the budget kept from the end, whole chunks
	maxMiddleParts = 3
	chunkDivisor   = 8 // chunk size = budget/8, min minChunkBytes
	minChunkBytes  = 256
	hintTermCap    = 6
	// assemblerOverhead reserves room for the marker, the hint line and the
	// per-excerpt headers. It is deliberately generous: exceeding the budget
	// is worse than a few unused bytes.
	assemblerOverhead = 512
	// maxNotableLines bounds the failure-line block. Enough for a full ctest
	// or pytest summary, small enough that it cannot crowd out the excerpts.
	maxNotableLines = 40
	// notableShare caps the failure-line block. A quarter of the budget keeps
	// a noisy log from turning the whole cut into error lines.
	notableShare = 25
	// notableGap is how many lines may separate two failure lines and still
	// have them read as one excerpt. A pytest traceback or ctest failure is a
	// handful of adjacent lines; 2 binds them into one block without gluing
	// unrelated failures hundreds of lines apart.
	notableGap = 2
	// notableGroupHeaderBytes reserves the "\n⋯ lines A-B ⋯\n" header when
	// sizing groups before they are rendered.
	notableGroupHeaderBytes = 32
	notableHeader           = "\n⋯ ctx-mode: notable lines ⋯\n"
)

// Chunk is one line-aligned slice of a text. StartLine/EndLine are 1-based and
// inclusive; an oversized single line is hard-cut into several chunks that all
// report that one line number.
type Chunk struct {
	StartLine int
	EndLine   int
	Text      string
}

// Split cuts text into chunks of at most maxBytes each. Chunks are line
// aligned whenever a line fits; a line longer than maxBytes is hard-cut into
// maxBytes pieces so a pathological one-line dump still yields bounded chunks.
// Concatenating every chunk's Text reproduces the input exactly.
func Split(text string, maxBytes int) []Chunk {
	if text == "" {
		return nil
	}
	if maxBytes <= 0 {
		maxBytes = len(text)
	}
	var chunks []Chunk
	var buf strings.Builder
	lineNo := 1
	start := 1
	for _, line := range strings.SplitAfter(text, "\n") {
		if line == "" { // trailing "" after a final newline
			continue
		}
		if len(line) > maxBytes {
			if buf.Len() > 0 {
				chunks = append(chunks, Chunk{StartLine: start, EndLine: lineNo - 1, Text: buf.String()})
				buf.Reset()
			}
			for len(line) > maxBytes {
				chunks = append(chunks, Chunk{StartLine: lineNo, EndLine: lineNo, Text: line[:maxBytes]})
				line = line[maxBytes:]
			}
			if line != "" {
				chunks = append(chunks, Chunk{StartLine: lineNo, EndLine: lineNo, Text: line})
			}
			lineNo++
			start = lineNo
			continue
		}
		if buf.Len() > 0 && buf.Len()+len(line) > maxBytes {
			chunks = append(chunks, Chunk{StartLine: start, EndLine: lineNo - 1, Text: buf.String()})
			buf.Reset()
			start = lineNo
		}
		buf.WriteString(line)
		lineNo++
	}
	if buf.Len() > 0 {
		chunks = append(chunks, Chunk{StartLine: start, EndLine: lineNo - 1, Text: buf.String()})
	}
	return chunks
}

// stopwords is a small English+German set. Intent strings are short; only the
// noisy connector words are worth dropping, not a full stemming pass.
var stopwords = map[string]struct{}{
	// English
	"the": {}, "and": {}, "for": {}, "with": {}, "was": {}, "were": {},
	"are": {}, "this": {}, "that": {}, "these": {}, "those": {}, "from": {},
	"have": {}, "has": {}, "had": {}, "not": {}, "but": {}, "you": {},
	"your": {}, "all": {}, "any": {}, "can": {}, "will": {}, "would": {},
	"could": {}, "should": {}, "into": {}, "out": {}, "its": {}, "did": {},
	"does": {}, "done": {}, "how": {}, "what": {}, "when": {}, "where": {},
	"which": {}, "who": {}, "why": {}, "about": {}, "after": {}, "before": {},
	"then": {}, "than": {}, "there": {}, "here": {}, "just": {}, "some": {},
	"get": {}, "got": {}, "use": {}, "used": {}, "using": {}, "one": {},
	"two": {}, "also": {}, "still": {}, "only": {}, "over": {}, "under": {},
	"more": {}, "most": {}, "very": {}, "too": {}, "per": {}, "via": {},
	"off": {}, "our": {}, "his": {}, "her": {}, "their": {}, "them": {},
	"they": {}, "she": {}, "him": {}, "been": {}, "being": {}, "because": {},
	"while": {}, "during": {}, "each": {}, "other": {}, "same": {}, "such": {},
	"like": {}, "make": {}, "made": {}, "much": {}, "many": {}, "now": {},
	"new": {}, "old": {}, "see": {}, "seen": {}, "say": {}, "said": {},
	// German
	"der": {}, "die": {}, "das": {}, "und": {}, "oder": {}, "ist": {},
	"ein": {}, "eine": {}, "einen": {}, "einem": {}, "einer": {}, "eines": {},
	"mit": {}, "von": {}, "zu": {}, "den": {}, "dem": {}, "des": {},
	"auf": {}, "für": {}, "nicht": {}, "ich": {}, "wir": {}, "sie": {},
	"es": {}, "im": {}, "als": {}, "auch": {}, "wie": {}, "bei": {},
	"aus": {}, "hat": {}, "haben": {}, "wird": {}, "werden": {}, "nach": {},
	"über": {}, "um": {}, "zum": {}, "zur": {}, "dass": {}, "wenn": {},
	"noch": {}, "nur": {}, "aber": {}, "so": {}, "man": {}, "kann": {},
	"muss": {}, "sind": {}, "war": {}, "wurde": {}, "durch": {}, "gegen": {},
}

// Terms turns free text into lowercase search terms: split on runs outside
// [a-z0-9_-/.], drop short words and stopwords, dedupe, preserve order.
func Terms(intent string) []string {
	var out []string
	seen := make(map[string]struct{})
	var word strings.Builder
	flush := func() {
		w := word.String()
		word.Reset()
		if len(w) < 3 {
			return
		}
		if _, stop := stopwords[w]; stop {
			return
		}
		if _, dup := seen[w]; dup {
			return
		}
		seen[w] = struct{}{}
		out = append(out, w)
	}
	for _, r := range strings.ToLower(intent) {
		switch {
		case r >= 'a' && r <= 'z', r >= '0' && r <= '9', r == '_', r == '-', r == '/', r == '.':
			word.WriteRune(r)
		default:
			flush()
		}
	}
	flush()
	return out
}

// Options carries everything Cut needs to describe what it did.
type Options struct {
	Budget   int
	Intent   string
	SourceID string
	Tool     string
}

// Result is Cut's output. KeptBytes is how many bytes of the original text the
// cut still shows — head, notable lines, excerpts and tail — so Stats reports
// what the model actually received.
type Result struct {
	Cut           bool
	Text          string
	OriginalBytes int
	KeptBytes     int
	CutLines      int
}

// notable is one failure-shaped line kept out of the cut region, rendered as
// "<line number>: <line>" so the model can cite or re-read it in the source.
type notable struct {
	line     int
	bodyLen  int
	rendered string
}

// notableWords are the failure vocabulary worth rescuing from the cut region,
// lowercased and matched as whole words. A per-line regexp over a 90 KB log
// spent milliseconds in case-folding backtracking; a substring scan is a
// fraction of that and the vocabulary is fixed, so there is nothing to parse.
var notableWords = []string{
	"error", "errors", "fatal", "panic", "traceback", "exception", "exceptions",
	"failed", "failure", "failures", "denied", "refused", "segfault",
	"out of memory", "no such file", "command not found", "timed out",
	"timeout", "warning", "warnings", "build failed",
}

// Cut trims text to opts.Budget bytes of head, failure-shaped lines, the best
// matching middle blocks and tail. Text at or under budget is returned
// untouched with Cut=false. If the budget is too small to hold even the marker
// and hint, the input is returned untouched rather than handing the model an
// over-budget lie.
func Cut(text string, opts Options) Result {
	budget := opts.Budget
	if budget <= 0 {
		budget = DefaultBudget
	}
	orig := len(text)
	passthrough := Result{Text: text, OriginalBytes: orig, KeptBytes: orig}
	if orig <= budget {
		return passthrough
	}

	headBudget := budget * headShare / 100
	tailBudget := budget * tailShare / 100
	chunkBytes := budget / chunkDivisor
	if chunkBytes < minChunkBytes {
		chunkBytes = minChunkBytes
	}
	if chunkBytes > headBudget {
		chunkBytes = headBudget
	}
	if chunkBytes > tailBudget {
		chunkBytes = tailBudget
	}
	if chunkBytes < 1 {
		chunkBytes = 1
	}
	chunks := Split(text, chunkBytes)
	if len(chunks) < 2 {
		return passthrough
	}

	// Head: whole chunks from the start while they fit the 30% share.
	headEnd := 0
	headLen := 0
	for headEnd < len(chunks) && headLen+len(chunks[headEnd].Text) <= headBudget {
		headLen += len(chunks[headEnd].Text)
		headEnd++
	}
	if headEnd == 0 {
		headEnd = 1
		headLen = len(chunks[0].Text)
	}

	// Tail: whole chunks from the end while they fit the 25% share, never
	// crossing the head.
	tailStart := len(chunks)
	tailLen := 0
	for tailStart > headEnd && tailLen+len(chunks[tailStart-1].Text) <= tailBudget {
		tailStart--
		tailLen += len(chunks[tailStart].Text)
	}
	if tailStart == len(chunks) && tailStart > headEnd {
		tailStart--
		tailLen = len(chunks[tailStart].Text)
	}

	terms := Terms(strings.Join([]string{opts.Intent, opts.Tool}, " "))
	swept := countLines(text)

	// Notables: the intent only names what the caller asked for ("pytest -q"),
	// which often appears nowhere in the output, so scoring alone leaves a real
	// failure in the cut region. Scan the region the excerpts may omit and keep
	// the failure-shaped lines. They are a quarter of the budget at most and
	// rank above the intent-scored excerpts.
	notableCap := budget * notableShare / 100
	notableBodyCap := notableCap - len(notableHeader)
	if notableBodyCap < 0 {
		notableBodyCap = 0
	}
	var notables []notable
	if headEnd < tailStart {
		regionFirst := chunks[headEnd].StartLine
		regionLast := swept
		if tailStart < len(chunks) {
			regionLast = chunks[tailStart].StartLine - 1
		}
		notables = collectNotables(text, regionFirst, regionLast, notableBodyCap)
	}
	notableLen := 0
	if len(notables) > 0 {
		notableLen = len(notableHeader)
		for _, n := range notables {
			notableLen += len(n.rendered)
		}
	}

	remaining := budget - headLen - tailLen - assemblerOverhead - notableLen
	if remaining < 0 {
		remaining = 0
	}
	type candidate struct {
		index int
		score float64
	}
	var candidates []candidate
	for i := headEnd; i < tailStart; i++ {
		if score := Score(chunks[i], terms); score > 0 {
			candidates = append(candidates, candidate{index: i, score: score})
		}
	}
	sort.Slice(candidates, func(i, j int) bool {
		if candidates[i].score != candidates[j].score {
			return candidates[i].score > candidates[j].score
		}
		return candidates[i].index < candidates[j].index
	})
	var picked []int
	used := 0
	for _, c := range candidates {
		if len(picked) == maxMiddleParts {
			break
		}
		size := len(chunks[c.index].Text) + excerptHeaderLen(chunks[c.index])
		if used+size > remaining {
			continue
		}
		picked = append(picked, c.index)
		used += size
	}
	sort.Ints(picked)

	// selection is everything assemble needs: how many head chunks, the
	// excerpt indices, the notable lines and where the tail starts. Keeping it
	// as data lets the budget passes below re-run assemble with one dimension
	// changed instead of threading partial strings around.
	type selection struct {
		headEnd   int
		tailStart int
		middles   []int
		notables  []notable
	}
	sel := selection{headEnd: headEnd, tailStart: tailStart, middles: picked, notables: notables}

	source := opts.SourceID
	if source == "" {
		source = "unknown"
	}
	tool := opts.Tool
	if tool == "" {
		tool = "tool"
	}
	hint := hintLine(source, terms)

	assemble := func(sel selection) (string, int, int) {
		var head strings.Builder
		var ranges []lineRange
		headLast := 0
		for _, c := range chunks[:sel.headEnd] {
			head.WriteString(c.Text)
			headLast = c.EndLine
			ranges = append(ranges, lineRange{c.StartLine, c.EndLine})
		}
		tailFirst := swept + 1
		if sel.tailStart < len(chunks) {
			tailFirst = chunks[sel.tailStart].StartLine
		}
		kept := head.Len()

		var middles strings.Builder
		var middleRanges []lineRange
		for _, i := range sel.middles {
			if i < sel.headEnd || i >= sel.tailStart {
				continue // the head or tail grew over this excerpt
			}
			c := chunks[i]
			fmt.Fprintf(&middles, "\n⋯ lines %d-%d ⋯\n%s", c.StartLine, c.EndLine, c.Text)
			middleRanges = append(middleRanges, lineRange{c.StartLine, c.EndLine})
			ranges = append(ranges, lineRange{c.StartLine, c.EndLine})
			kept += len(c.Text)
		}

		var visible []notable
		for _, n := range sel.notables {
			if n.line <= headLast || n.line >= tailFirst || withinRanges(middleRanges, n.line) {
				continue // already visible in the head, an excerpt or the tail
			}
			visible = append(visible, n)
		}
		notableText, notableKept, notableRanges := renderNotables(groupNotables(visible), notableBodyCap)
		ranges = append(ranges, notableRanges...)
		kept += notableKept

		var tail strings.Builder
		for _, c := range chunks[sel.tailStart:] {
			tail.WriteString(c.Text)
			ranges = append(ranges, lineRange{c.StartLine, c.EndLine})
			kept += len(c.Text)
		}

		cutLines := swept - mergedLineCount(ranges)
		if cutLines < 0 {
			cutLines = 0
		}

		var body strings.Builder
		body.WriteString(head.String())
		fmt.Fprintf(&body,
			"\n⋯ ctx-mode: %s result %s → %s, %d of %d lines cut · source %s ⋯\n",
			tool, humanBytes(orig), humanBytes(kept), cutLines, swept, source)
		if notableText != "" {
			body.WriteString(notableHeader)
			body.WriteString(notableText)
			// Excerpt blocks open with their own blank line; the tail does
			// not, so keep the notable block from running into it.
			if middles.Len() == 0 {
				body.WriteString("\n")
			}
		}
		body.WriteString(middles.String())
		if tail.Len() > 0 {
			if !strings.HasSuffix(body.String(), "\n") {
				body.WriteString("\n")
			}
			body.WriteString(tail.String())
		}
		body.WriteString(hint)
		return body.String(), kept, cutLines
	}

	out, kept, cutLines := assemble(sel)
	// The reserve is an estimate; enforce the hard budget by dropping the
	// notable block first, then excerpts, then tail and head chunks, and
	// finally give up (pass-through) if even the marker and hint cannot fit.
	for len(out) > budget && len(sel.notables) > 0 {
		sel.notables = sel.notables[:len(sel.notables)-1]
		out, kept, cutLines = assemble(sel)
	}
	for len(out) > budget && len(sel.middles) > 0 {
		sel.middles = sel.middles[:len(sel.middles)-1]
		out, kept, cutLines = assemble(sel)
	}
	for len(out) > budget && sel.tailStart < len(chunks) {
		sel.tailStart++
		out, kept, cutLines = assemble(sel)
	}
	for len(out) > budget && sel.headEnd > 0 {
		sel.headEnd--
		out, kept, cutLines = assemble(sel)
	}
	if len(out) > budget {
		return passthrough
	}

	// Fill: the shares above are ceilings, not targets. When intent scoring
	// found no middle block, head and tail cover about half the budget and the
	// rest is exactly the output the model needed. Grow both sides one chunk at
	// a time, head first, until neither side has room for another chunk.
	// Keeping them in step stops the head from swallowing the tail. assemble
	// filters excerpts and notables the growth covered, so no line is shown
	// twice.
	if len(sel.middles) == 0 {
		fillSide := func(head bool) bool {
			trial := sel
			if head {
				if trial.headEnd >= trial.tailStart {
					return false
				}
				trial.headEnd++
			} else {
				if trial.tailStart <= trial.headEnd {
					return false
				}
				trial.tailStart--
			}
			trialOut, trialKept, trialCut := assemble(trial)
			if len(trialOut) > budget {
				return false
			}
			sel, out, kept, cutLines = trial, trialOut, trialKept, trialCut
			return true
		}
		for len(out) < budget {
			grew := fillSide(true)
			if fillSide(false) {
				grew = true
			}
			if !grew {
				break
			}
		}
	}
	return Result{Cut: true, Text: out, OriginalBytes: orig, KeptBytes: kept, CutLines: cutLines}
}

// isNotableLine reports whether a line looks like a failure rather than a
// routine log line. Vocabulary hits must be whole words: "terror" and
// "timeouts" are not failures. A hit framed as a counter reading zero ("0
// errors", "no failures", "errors: 0", "warnings: 0") is a healthy summary,
// so those lines stay out. A bare status followed by ':' is a line label
// ("line 401:"), not a status.
func isNotableLine(line string) bool {
	lower := strings.ToLower(line)
	for _, word := range notableWords {
		for at := 0; at <= len(lower); {
			i := wholeWordIndex(lower, word, at)
			if i < 0 {
				break
			}
			if !isBenignCount(lower, i, i+len(word)) {
				return true
			}
			at = i + len(word)
		}
	}
	return hasBareStatus(lower)
}

// wholeWordIndex returns the first index of needle at or after from where the
// match is not glued to a surrounding word byte.
func wholeWordIndex(hay, needle string, from int) int {
	for from <= len(hay) {
		i := strings.Index(hay[from:], needle)
		if i < 0 {
			return -1
		}
		i += from
		end := i + len(needle)
		if (i == 0 || !isWordByte(hay[i-1])) && (end == len(hay) || !isWordByte(hay[end])) {
			return i
		}
		from = i + 1
	}
	return -1
}

// isBenignCount reports whether a vocabulary hit at [start,end) is a counter
// reading zero. The zero may sit before the word ("0 errors", "no failures")
// or after it ("errors: 0", "warnings: 0"). A nonzero count ("3 errors") is
// still a failure and keeps the line.
func isBenignCount(lower string, start, end int) bool {
	if isSummaryPrefix(lower[:start]) {
		return true
	}
	rest := lower[end:]
	trimmed := strings.TrimLeft(rest, " \t:=")
	if len(trimmed) == len(rest) { // no separator: a number glued to the word is not a count
		return false
	}
	return hasZeroCount(trimmed)
}

// hasZeroCount reports whether s opens with a standalone zero.
func hasZeroCount(s string) bool {
	if s == "" || s[0] != '0' {
		return false
	}
	return len(s) == 1 || !isDigit(s[1]) && s[1] != '.'
}

// hasBareStatus reports a standalone 3-digit 4xx/5xx token presented as an
// HTTP status or an exit code. A token glued to a word, followed by more
// digits, or ending a "401:" line label is a number, not a status — and so is
// a counter in prose ("tick 400", "part 500"), which is why the token also
// needs status-shaped surroundings (statusContext). Without that guard every
// 4xx/5xx line number in a log was rescued as a failure and crowded the real
// one out of the capped block.
func hasBareStatus(lower string) bool {
	for i := 0; i+2 < len(lower); i++ {
		if c := lower[i]; c != '4' && c != '5' {
			continue
		}
		if i > 0 && isWordByte(lower[i-1]) {
			continue
		}
		if !isDigit(lower[i+1]) || !isDigit(lower[i+2]) {
			continue
		}
		if i+3 < len(lower) {
			if next := lower[i+3]; isWordByte(next) || next == ':' {
				continue
			}
		}
		if isSummaryPrefix(lower[:i]) || !statusContext(lower, i) {
			continue
		}
		return true
	}
	return false
}

// statusContext reports whether a 3-digit token at offset i is framed as a
// status rather than embedded in prose: alone on the line, right after an
// opening delimiter, or near a status word ("HTTP/1.1 404", "exit code 500").
// "routine worker heartbeat tick 400 nothing to see" is mid-sentence and does
// not qualify.
func statusContext(lower string, i int) bool {
	if strings.TrimSpace(lower[:i]) == "" || strings.TrimSpace(lower[i+3:]) == "" {
		return true
	}
	if i > 0 {
		switch lower[i-1] {
		case ':', '=', '(', '[':
			return true
		}
	}
	window := lower[:i]
	if len(window) > 32 {
		window = window[len(window)-32:]
	}
	for _, cue := range []string{"status", "code", "http/", "response", "error", "exit", "returned"} {
		if strings.Contains(window, cue) {
			return true
		}
	}
	return false
}

func isDigit(c byte) bool { return c >= '0' && c <= '9' }

func isWordByte(c byte) bool {
	return c == '_' || c >= 'a' && c <= 'z' || c >= '0' && c <= '9' || c >= 0x80
}

// isSummaryPrefix reports a zero count framing a vocabulary word: "0 ", "no ".
// The zero must stand alone, so "10 errors" keeps its failure.
func isSummaryPrefix(prefix string) bool {
	if strings.HasSuffix(prefix, "no ") {
		return true
	}
	if !strings.HasSuffix(prefix, "0 ") {
		return false
	}
	return len(prefix) == 2 || !isDigit(prefix[len(prefix)-3])
}

// collectNotables walks lines first..last (1-based, inclusive) in file order
// and returns at most maxNotableLines failure-shaped ones, each rendered as
// "<line number>: <line>", while the rendered block plus the excerpt headers
// its grouping will add stays within capBytes. A line too large to fit the cap
// is skipped rather than truncating it into a different claim.
func collectNotables(text string, first, last, capBytes int) []notable {
	if last < first || capBytes <= 0 {
		return nil
	}
	var out []notable
	used := 0
	prevLine := 0
	lineNo := 1
	for _, raw := range strings.SplitAfter(text, "\n") {
		if lineNo > last {
			break
		}
		if raw == "" {
			continue
		}
		if lineNo >= first && isNotableLine(raw) {
			body := strings.TrimRight(raw, "\r\n")
			if len(body) <= capBytes {
				rendered := strconv.Itoa(lineNo) + ": " + body + "\n"
				cost := len(rendered)
				if len(out) == 0 || lineNo-prevLine > notableGap {
					cost += notableGroupHeaderBytes
				}
				if used+cost <= capBytes {
					out = append(out, notable{line: lineNo, bodyLen: len(body), rendered: rendered})
					used += cost
					prevLine = lineNo
					if len(out) == maxNotableLines {
						break
					}
				}
			}
		}
		lineNo++
	}
	return out
}

// notableGroup is a run of failure lines close enough together to read as one
// excerpt: start-end is the span of matched lines, lines carries them in file
// order.
type notableGroup struct {
	start int
	end   int
	lines []notable
}

// groupNotables binds consecutive failure lines that sit within notableGap
// lines of each other into one group, so a traceback reads as a block instead
// of four loosely related lines.
func groupNotables(lines []notable) []notableGroup {
	var groups []notableGroup
	for _, n := range lines {
		if k := len(groups) - 1; k >= 0 && n.line-groups[k].end <= notableGap {
			groups[k].end = n.line
			groups[k].lines = append(groups[k].lines, n)
			continue
		}
		groups = append(groups, notableGroup{start: n.line, end: n.line, lines: []notable{n}})
	}
	return groups
}

// renderNotables prints the groups as line-numbered excerpts in the same shape
// as a scored middle block, stopping before capBytes. It returns the block,
// how many original bytes it shows, and the line spans it covers so callers
// can count the cut lines once.
func renderNotables(groups []notableGroup, capBytes int) (string, int, []lineRange) {
	if capBytes <= 0 {
		return "", 0, nil
	}
	var b strings.Builder
	kept := 0
	var ranges []lineRange
	for _, g := range groups {
		var lines strings.Builder
		var emitted []notable
		for _, n := range g.lines {
			// The header is sized with the widest form first so a short group
			// never overruns the cap on its own last line.
			if b.Len()+notableGroupHeaderBytes+lines.Len()+len(n.rendered) > capBytes {
				break
			}
			lines.WriteString(n.rendered)
			emitted = append(emitted, n)
			kept += n.bodyLen
		}
		if len(emitted) == 0 {
			continue
		}
		first, last := emitted[0].line, emitted[len(emitted)-1].line
		fmt.Fprintf(&b, "\n⋯ lines %d-%d ⋯\n", first, last)
		b.WriteString(lines.String())
		for _, n := range emitted {
			ranges = append(ranges, lineRange{n.line, n.line})
		}
	}
	return b.String(), kept, ranges
}

// lineRange is one 1-based inclusive span of displayed lines.
type lineRange struct {
	start int
	end   int
}

// withinRanges reports whether line falls inside any span.
func withinRanges(ranges []lineRange, line int) bool {
	for _, r := range ranges {
		if line >= r.start && line <= r.end {
			return true
		}
	}
	return false
}

// mergedLineCount counts the distinct lines covered by ranges. Overlapping
// spans are common — hard-cut chunks repeat a line number and a notable line
// can sit inside an excerpt — and counting them twice would understate how
// many lines were cut.
func mergedLineCount(ranges []lineRange) int {
	if len(ranges) == 0 {
		return 0
	}
	sorted := make([]lineRange, len(ranges))
	copy(sorted, ranges)
	sort.Slice(sorted, func(i, j int) bool { return sorted[i].start < sorted[j].start })
	total := 0
	cur := sorted[0]
	for _, r := range sorted[1:] {
		if r.start <= cur.end+1 {
			if r.end > cur.end {
				cur.end = r.end
			}
			continue
		}
		total += cur.end - cur.start + 1
		cur = r
	}
	return total + cur.end - cur.start + 1
}

// Score counts case-insensitive term hits in chunk.Text, plus a small bonus
// for a chunk that mentions a term early: a match in the first quarter is
// usually a definition or an error headline, not an incidental repeat.
func Score(chunk Chunk, terms []string) float64 {
	if len(terms) == 0 || chunk.Text == "" {
		return 0
	}
	lower := strings.ToLower(chunk.Text)
	score := 0.0
	for _, term := range terms {
		term = strings.ToLower(term)
		if term == "" {
			continue
		}
		hits := strings.Count(lower, term)
		if hits == 0 {
			continue
		}
		score += float64(hits)
		if first := strings.Index(lower, term); first >= 0 && first < len(chunk.Text)/4 {
			score += 0.5
		}
	}
	return score
}

// hintLine is the trailing instruction the model reads: which source holds the
// full result and what to search for.
func hintLine(source string, terms []string) string {
	quoted := make([]string, 0, hintTermCap)
	for _, term := range terms {
		if len(quoted) == hintTermCap {
			break
		}
		quoted = append(quoted, strconv.Quote(term))
	}
	return fmt.Sprintf(
		"\n⋯ ctx-mode: source %s holds the full result. ctx_search(queries=[%s], source=%q) returns the cut lines; omit source to search every cut result of this session. ⋯",
		source, strings.Join(quoted, ", "), source)
}

func excerptHeaderLen(chunk Chunk) int {
	return len(fmt.Sprintf("\n⋯ lines %d-%d ⋯\n", chunk.StartLine, chunk.EndLine))
}

func countLines(text string) int {
	if text == "" {
		return 0
	}
	lines := strings.Count(text, "\n")
	if !strings.HasSuffix(text, "\n") {
		lines++
	}
	return lines
}

// humanBytes renders 812 → "812 B", 9_625 → "9.4 KB", 421_888 → "412 KB".
func humanBytes(n int) string {
	if n < 1024 {
		return fmt.Sprintf("%d B", n)
	}
	units := []string{"KB", "MB", "GB", "TB"}
	value := float64(n) / 1024
	unit := 0
	for value >= 1024 && unit < len(units)-1 {
		value /= 1024
		unit++
	}
	rendered := strconv.FormatFloat(value, 'f', 1, 64)
	rendered = strings.TrimSuffix(rendered, ".0")
	return rendered + " " + units[unit]
}
