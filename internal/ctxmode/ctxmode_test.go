package ctxmode

import (
	"fmt"
	"regexp"
	"strings"
	"testing"
)

func TestSplitLineAlignment(t *testing.T) {
	text := "alpha\nbeta\n" + strings.Repeat("z", 20) + "\nomega\n"
	chunks := Split(text, 8)

	var joined strings.Builder
	for _, chunk := range chunks {
		if len(chunk.Text) > 8 {
			t.Fatalf("chunk exceeds maxBytes: %d bytes (%q)", len(chunk.Text), chunk.Text)
		}
		if chunk.StartLine < 1 || chunk.EndLine < chunk.StartLine {
			t.Fatalf("invalid line range %d-%d", chunk.StartLine, chunk.EndLine)
		}
		joined.WriteString(chunk.Text)
	}
	if joined.String() != text {
		t.Fatalf("chunks do not reproduce the input:\n got %q\nwant %q", joined.String(), text)
	}

	if chunk := chunks[0]; chunk.StartLine != 1 || chunk.EndLine != 1 || chunk.Text != "alpha\n" {
		t.Fatalf("first chunk = %+v", chunk)
	}
	if chunk := chunks[1]; chunk.StartLine != 2 || chunk.EndLine != 2 || chunk.Text != "beta\n" {
		t.Fatalf("second chunk = %+v", chunk)
	}
	// The 20-byte line is hard-cut into 8/8/5-byte pieces, all line 3.
	hardCut := chunks[2:5]
	for _, chunk := range hardCut {
		if chunk.StartLine != 3 || chunk.EndLine != 3 {
			t.Fatalf("hard-cut chunk reported lines %d-%d", chunk.StartLine, chunk.EndLine)
		}
	}
	if chunk := chunks[5]; chunk.StartLine != 4 || chunk.EndLine != 4 || chunk.Text != "omega\n" {
		t.Fatalf("last chunk = %+v", chunk)
	}
}

func TestSplitEmpty(t *testing.T) {
	if chunks := Split("", 64); chunks != nil {
		t.Fatalf("Split(\"\") = %+v, want nil", chunks)
	}
}

func TestTerms(t *testing.T) {
	got := Terms("Why did the build FAIL on timeout, build? TIMEOUT x1")
	want := []string{"build", "fail", "timeout"}
	if strings.Join(got, ",") != strings.Join(want, ",") {
		t.Fatalf("Terms = %v, want %v", got, want)
	}
	german := Terms("Der Build ist mit Timeout fehlgeschlagen")
	for _, dropped := range []string{"der", "ist", "mit"} {
		for _, term := range german {
			if term == dropped {
				t.Fatalf("stopword %q survived: %v", dropped, german)
			}
		}
	}
	for _, kept := range []string{"build", "timeout", "fehlgeschlagen"} {
		found := false
		for _, term := range german {
			found = found || term == kept
		}
		if !found {
			t.Fatalf("expected term %q in %v", kept, german)
		}
	}
}

func TestCutSmallInputUnchanged(t *testing.T) {
	text := "short result\n"
	result := Cut(text, Options{Budget: 1024, Intent: "short", SourceID: "s-abc123", Tool: "terminal"})
	if result.Cut {
		t.Fatalf("small input was cut: %+v", result)
	}
	if result.Text != text {
		t.Fatalf("text changed: %q", result.Text)
	}
	if result.OriginalBytes != len(text) || result.KeptBytes != len(text) || result.CutLines != 0 {
		t.Fatalf("unexpected sizes: %+v", result)
	}
}

func TestCutKeepsHeadTailMarkerAndMatch(t *testing.T) {
	var text strings.Builder
	for i := 1; i <= 900; i++ {
		if i == 150 {
			text.WriteString("TIMEOUT: build step failed after 30s\n")
			continue
		}
		fmt.Fprintf(&text, "line %03d: routine output %s\n", i, strings.Repeat("x", 40))
	}
	original := text.String()
	budget := 4096
	result := Cut(original, Options{
		Budget:   budget,
		Intent:   "why did the build fail with timeout",
		SourceID: "s-1a2b3c",
		Tool:     "terminal",
	})

	if !result.Cut {
		t.Fatal("expected a cut")
	}
	if len(result.Text) > budget {
		t.Fatalf("cut output is %d bytes, over budget %d", len(result.Text), budget)
	}
	if result.OriginalBytes != len(original) {
		t.Fatalf("OriginalBytes = %d, want %d", result.OriginalBytes, len(original))
	}
	if result.KeptBytes <= 0 || result.KeptBytes >= len(original) {
		t.Fatalf("KeptBytes = %d", result.KeptBytes)
	}
	if result.CutLines <= 0 {
		t.Fatalf("CutLines = %d", result.CutLines)
	}
	for _, want := range []string{
		"line 001:",
		"line 900:",
		"TIMEOUT: build step failed after 30s",
		"⋯ ctx-mode: terminal result",
		"source s-1a2b3c",
		`ctx_search(queries=[`,
		`source="s-1a2b3c"`,
	} {
		if !strings.Contains(result.Text, want) {
			t.Fatalf("cut output missing %q", want)
		}
	}
	if !regexp.MustCompile(`⋯ lines \d+-\d+ ⋯`).MatchString(result.Text) {
		t.Fatal("cut output has no excerpt header")
	}
	if !strings.Contains(result.Text, "⋯ ctx-mode: source s-1a2b3c holds the full result.") {
		t.Fatal("cut output does not end with the hint block")
	}
	if !strings.HasSuffix(result.Text, "⋯") {
		t.Fatal("cut output does not end with the hint line")
	}
}

func TestCutMarkerCarriesHumanSizes(t *testing.T) {
	text := strings.Repeat("some line of terminal output\n", 5000)
	result := Cut(text, Options{Budget: 2048, SourceID: "s-deadbe", Tool: "terminal"})
	if !result.Cut {
		t.Fatal("expected a cut")
	}
	if !strings.Contains(result.Text, "⋯ ctx-mode: terminal result ") {
		t.Fatal("marker missing")
	}
	if !strings.Contains(result.Text, "lines cut · source s-deadbe ⋯") {
		t.Fatalf("marker malformed: %q", result.Text[:400])
	}
	if len(result.Text) > 2048 {
		t.Fatalf("cut output over budget: %d", len(result.Text))
	}
}

func TestHumanBytes(t *testing.T) {
	cases := []struct {
		in   int
		want string
	}{
		{812, "812 B"},
		{9625, "9.4 KB"},
		{421888, "412 KB"},
		{1258291, "1.2 MB"},
	}
	for _, tc := range cases {
		if got := humanBytes(tc.in); got != tc.want {
			t.Fatalf("humanBytes(%d) = %q, want %q", tc.in, got, tc.want)
		}
	}
}

// fillerLog builds count lines of routine output, optionally replacing one line.
func fillerLog(count int, markerLine int, marker string) string {
	var b strings.Builder
	for i := 1; i <= count; i++ {
		if i == markerLine {
			b.WriteString(marker)
			b.WriteString("\n")
			continue
		}
		fmt.Fprintf(&b, "line %04d: filler %s\n", i, strings.Repeat("x", 5))
	}
	return b.String()
}

// Regression for the field report: 4001 lines / ~90 KiB, the failure line
// carries the words "ERROR db timeout" but the intent ("pytest -q") appears
// nowhere, so intent scoring picks no middle block. Head and tail alone are
// ~55% of the budget and the old cut returned 7.3 KiB of 16 KiB.
func TestCutFillsBudgetWhenIntentMatchesNothing(t *testing.T) {
	input := fillerLog(4000, 0, "")
	if len(input) < 90*1024 || len(input) > 100*1024 {
		t.Fatalf("test premise: input is %d bytes, want ~90 KiB", len(input))
	}
	budget := DefaultBudget
	result := Cut(input, Options{
		Budget:   budget,
		Intent:   "pytest -q",
		SourceID: "s-feed01",
		Tool:     "terminal",
	})
	if !result.Cut {
		t.Fatal("expected a cut")
	}
	if len(result.Text) > budget {
		t.Fatalf("cut output is %d bytes, over budget %d", len(result.Text), budget)
	}
	if min := budget * 3 / 4; len(result.Text) < min {
		t.Fatalf("cut output is %d bytes, want at least 75%% of the %d-byte budget", len(result.Text), budget)
	}
	if result.KeptBytes > len(result.Text) {
		t.Fatalf("KeptBytes %d exceeds the %d returned bytes", result.KeptBytes, len(result.Text))
	}
	// Filling must not duplicate: every line of the output is distinct.
	seen := map[string]struct{}{}
	for _, line := range strings.Split(strings.TrimSuffix(result.Text, "\n"), "\n") {
		if line == "" || strings.HasPrefix(line, "⋯") {
			continue
		}
		if _, dup := seen[line]; dup {
			t.Fatalf("line repeated in the cut output: %q", line)
		}
		seen[line] = struct{}{}
	}
}

// Regression for the same field report, the visible half: the failure line at
// 2000 of 4001 must survive a cut whose intent terms appear nowhere in it.
func TestCutKeepsNotableLineWhenIntentMissesIt(t *testing.T) {
	const markerLine = 2000
	const marker = "line 2000: filler ERROR db timeout shard 7"
	input := fillerLog(4001, markerLine, marker)
	result := Cut(input, Options{
		Budget:   DefaultBudget,
		Intent:   "pytest -q",
		SourceID: "s-feed02",
		Tool:     "terminal",
	})
	if !result.Cut {
		t.Fatal("expected a cut")
	}
	if len(result.Text) > DefaultBudget {
		t.Fatalf("cut output is %d bytes, over budget %d", len(result.Text), DefaultBudget)
	}
	if !strings.Contains(result.Text, "⋯ ctx-mode: notable lines ⋯") {
		t.Fatal("cut output has no notable-lines block")
	}
	if !strings.Contains(result.Text, "2000: "+marker) {
		t.Fatalf("cut output lost the failure line; got:\n%s", result.Text)
	}
	if n := strings.Count(result.Text, marker); n != 1 {
		t.Fatalf("failure line appears %d times", n)
	}
}

func TestCutNotableLinesSkipSummaryCounts(t *testing.T) {
	input := fillerLog(4001, 0, "")
	// Two summary lines that must be treated as healthy, one real failure.
	summary := "checks: 0 errors, 0 failed, no errors\n"
	real := "connector: dial tcp 10.0.0.7:5432: connection refused\n"
	lines := strings.Split(input, "\n")
	lines[1500] = summary
	lines[2500] = real
	input = strings.Join(lines, "\n")

	result := Cut(input, Options{
		Budget:   DefaultBudget,
		Intent:   "pytest -q",
		SourceID: "s-feed03",
		Tool:     "terminal",
	})
	if !result.Cut {
		t.Fatal("expected a cut")
	}
	if strings.Contains(result.Text, "0 errors") {
		t.Fatalf("summary line collected as notable; got:\n%s", result.Text)
	}
	if !strings.Contains(result.Text, "connection refused") {
		t.Fatalf("real failure line missing from the cut; got:\n%s", result.Text)
	}
}

func TestCutNotableBlockNotCrowdedByCounters(t *testing.T) {
	// The field shape that exposed the loose bare-status rule: thousands of
	// routine lines whose tick counters fall in 400..599. The real failure
	// must still be the line that reaches the model.
	const markerLine = 1000
	const marker = "FATAL database connection refused"
	var b strings.Builder
	for i := 1; i <= 3001; i++ {
		if i == markerLine {
			fmt.Fprintf(&b, "%05d %s\n", i, marker)
			continue
		}
		fmt.Fprintf(&b, "%05d routine worker heartbeat tick %d nothing to see here\n", i, i)
	}
	input := b.String()
	result := Cut(input, Options{
		Budget:   DefaultBudget,
		Intent:   "what happened",
		SourceID: "s-feed05",
		Tool:     "terminal",
	})
	if !result.Cut {
		t.Fatal("expected a cut")
	}
	if !strings.Contains(result.Text, marker) {
		t.Fatalf("counter lines crowded the failure line out of the cut; got:\n%s", result.Text)
	}
	if n := strings.Count(result.Text, marker); n != 1 {
		t.Fatalf("failure line appears %d times", n)
	}
}

func TestCutNotableLineInsideExcerptIsNotRepeated(t *testing.T) {
	const markerLine = 1500
	const marker = "kaboom CRITICAL failed deploy step"
	input := fillerLog(3000, markerLine, marker)
	result := Cut(input, Options{
		Budget:   DefaultBudget,
		Intent:   "kaboom", // scores the chunk that already holds the line
		SourceID: "s-feed04",
		Tool:     "terminal",
	})
	if !result.Cut {
		t.Fatal("expected a cut")
	}
	if !regexp.MustCompile(`⋯ lines \d+-\d+ ⋯`).MatchString(result.Text) {
		t.Fatal("expected an intent-scored excerpt")
	}
	if n := strings.Count(result.Text, marker); n != 1 {
		t.Fatalf("notable line shown %d times, want once (excerpt already holds it)", n)
	}
}

// The budget is a floor as well as a ceiling: when the intent terms appear
// nowhere, head and tail must grow until the kept text uses most of it.
func TestCutFillsBudgetWithoutIntentMatch(t *testing.T) {
	input := fillerLog(4000, 0, "")
	budget := DefaultBudget
	result := Cut(input, Options{
		Budget:   budget,
		Intent:   "pytest -q",
		SourceID: "s-fill01",
		Tool:     "terminal",
	})
	if !result.Cut {
		t.Fatal("expected a cut")
	}
	if len(result.Text) < budget*3/4 {
		t.Fatalf("cut output is %d bytes, want at least 75%% of the %d-byte budget", len(result.Text), budget)
	}
	if len(result.Text) > budget {
		t.Fatalf("cut output is %d bytes, over budget %d", len(result.Text), budget)
	}
}

// The field case behind the notable-line pass: the intent ("pytest -q") names
// nothing in the log, and the one line that matters says ERROR.
func TestCutKeepsNotableErrorLine(t *testing.T) {
	const markerLine = 2000
	const marker = "line 2000: filler ERROR db timeout shard 7"
	input := fillerLog(4000, markerLine, marker)
	result := Cut(input, Options{
		Budget:   DefaultBudget,
		Intent:   "pytest -q",
		SourceID: "s-fill02",
		Tool:     "terminal",
	})
	if !result.Cut {
		t.Fatal("expected a cut")
	}
	if !strings.Contains(result.Text, "db timeout shard 7") {
		t.Fatalf("cut output lost the error line; got:\n%s", result.Text)
	}
	if !strings.Contains(result.Text, "2000") {
		t.Fatal("cut output does not name the error line's number")
	}
	if len(result.Text) > DefaultBudget {
		t.Fatalf("cut output is %d bytes, over budget %d", len(result.Text), DefaultBudget)
	}
}

// A log whose only vocabulary is zero counts is healthy: no notable block, and
// the budget must still be filled.
func TestCutIgnoresBenignCounters(t *testing.T) {
	input := fillerLog(4000, 0, "")
	lines := strings.Split(input, "\n")
	lines[1500] = "checks: 0 errors, 0 failed, no failures"
	lines[2500] = "warnings: 0"
	lines[3000] = "summary: 0 warnings, 0 exceptions"
	input = strings.Join(lines, "\n")

	result := Cut(input, Options{
		Budget:   DefaultBudget,
		Intent:   "pytest -q",
		SourceID: "s-fill03",
		Tool:     "terminal",
	})
	if !result.Cut {
		t.Fatal("expected a cut")
	}
	if strings.Contains(result.Text, "notable lines") {
		t.Fatalf("zero-counter lines opened a notable block; got:\n%s", result.Text)
	}
	if len(result.Text) < DefaultBudget*3/4 {
		t.Fatalf("cut output is %d bytes, want at least 75%% of the %d-byte budget", len(result.Text), DefaultBudget)
	}
}

// Whatever the log size, the cut output including every marker and header must
// fit the budget.
func TestCutNeverExceedsBudget(t *testing.T) {
	input := strings.Repeat("routine output line with some words on it\n", 5000)
	if len(input) < 200*1024 {
		t.Fatalf("test premise: input is %d bytes, want >= 200 KB", len(input))
	}
	budget := 4096
	result := Cut(input, Options{
		Budget:   budget,
		Intent:   "pytest -q",
		SourceID: "s-fill04",
		Tool:     "terminal",
	})
	if !result.Cut {
		t.Fatal("expected a cut")
	}
	if len(result.Text) > budget {
		t.Fatalf("cut output is %d bytes, over budget %d", len(result.Text), budget)
	}
}

// Nearby failures read as one excerpt; distant ones get their own.
func TestCutNotableLinesGroupNearbyFailures(t *testing.T) {
	input := fillerLog(4000, 0, "")
	lines := strings.Split(input, "\n")
	lines[1500] = "ERROR step 1500 failed"
	lines[1501] = "ERROR step 1501 failed"
	lines[2000] = "ERROR step 2000 failed"
	lines[2001] = "ERROR step 2001 failed" // adjacent: same group as 2000
	lines[3000] = "ERROR step 3000 failed" // far away: own group
	lines[3002] = "ERROR step 3003 failed" // two lines away: same group as 3000
	input = strings.Join(lines, "\n")

	result := Cut(input, Options{
		Budget:   DefaultBudget,
		Intent:   "pytest -q",
		SourceID: "s-group1",
		Tool:     "terminal",
	})
	if !result.Cut {
		t.Fatal("expected a cut")
	}
	for _, want := range []string{"⋯ lines 1501-1502 ⋯", "⋯ lines 2001-2002 ⋯", "⋯ lines 3001-3003 ⋯"} {
		if !strings.Contains(result.Text, want) {
			t.Fatalf("notable groups missing %q", want)
		}
	}
	if !strings.Contains(result.Text, "3003: ERROR step 3003 failed") {
		t.Fatal("grouped failure line missing its line number")
	}
}

// A failure line the head, tail or a scored excerpt already shows must not be
// repeated by the notable block.
func TestCutNotableLinesSkipAlreadyVisibleLines(t *testing.T) {
	const early = "ERROR keystone failure in the first lines"
	input := fillerLog(4000, 0, "")
	lines := strings.Split(input, "\n")
	lines[3] = early // inside the head
	input = strings.Join(lines, "\n")

	result := Cut(input, Options{
		Budget:   DefaultBudget,
		Intent:   "pytest -q",
		SourceID: "s-dedup1",
		Tool:     "terminal",
	})
	if !result.Cut {
		t.Fatal("expected a cut")
	}
	if n := strings.Count(result.Text, early); n != 1 {
		t.Fatalf("head line repeated %d times by the notable block", n)
	}
	if strings.Contains(result.Text, "4: "+early) {
		t.Fatal("notable block repeated a line the head already shows")
	}
}

// The notable block is a quarter of the budget at most, even when every cut
// line is a failure.
func TestCutNotableBlockStaysWithinQuarterBudget(t *testing.T) {
	var b strings.Builder
	for i := 1; i <= 4000; i++ {
		if i%40 == 0 {
			fmt.Fprintf(&b, "line %04d: ERROR database shard 7 failure %s\n", i, strings.Repeat("y", 120))
			continue
		}
		fmt.Fprintf(&b, "line %04d: filler xxxxx\n", i)
	}
	budget := DefaultBudget
	result := Cut(b.String(), Options{
		Budget:   budget,
		Intent:   "pytest -q",
		SourceID: "s-quota1",
		Tool:     "terminal",
	})
	if !result.Cut {
		t.Fatal("expected a cut")
	}
	block := notableBlockLen(result.Text)
	if block < 0 {
		t.Fatal("expected a notable block")
	}
	if block == 0 {
		t.Fatal("notable block is empty")
	}
	if block > budget/4 {
		t.Fatalf("notable block is %d bytes, want at most a quarter of the %d-byte budget", block, budget)
	}
}

// notableBlockLen measures the notable block: its marker, the group headers
// and the line-numbered failures, stopping at the first line that is neither.
func notableBlockLen(text string) int {
	const header = "\n⋯ ctx-mode: notable lines ⋯\n"
	i := strings.Index(text, header)
	if i < 0 {
		return -1
	}
	n := len(header)
	rest := text[i+len(header):]
	for {
		line, tail, _ := strings.Cut(rest, "\n")
		if !strings.HasPrefix(line, "⋯ lines ") && !numberedExcerptLine(line) {
			return n
		}
		n += len(line) + 1
		rest = tail
	}
}

// numberedExcerptLine reports a "<digits>: <text>" line, the shape a notable
// excerpt uses.
func numberedExcerptLine(line string) bool {
	digits, rest, ok := strings.Cut(line, ": ")
	if !ok || digits == "" {
		return false
	}
	for _, r := range digits {
		if r < '0' || r > '9' {
			return false
		}
	}
	return rest != ""
}

// Vocabulary hits count only as whole words, and a zero count on either side
// of the word marks a healthy summary.
func TestIsNotableLineWholeWordsAndZeroCounts(t *testing.T) {
	cases := []struct {
		line string
		want bool
	}{
		{"recovering from terror attack in the queue", false},
		{"client request timeouts are benign here", false},
		{"the segfault handler restarted the worker", true},
		{"kernel: out of memory, killing process", true},
		{"bash: foo: command not found", true},
		{"build failed after 12s", true},
		{"there were 3 errors in the run", true},
		{"there were 10 errors in the run", true},
		{"errors: 0", false},
		{"warning: 0", false},
		{"3 warnings during import", true},
		{"exceptions: 0", false},
		{"no such file or directory", true},
		{"0 errors, 0 warnings", false},
	}
	for _, tc := range cases {
		if got := isNotableLine(tc.line); got != tc.want {
			t.Fatalf("isNotableLine(%q) = %v, want %v", tc.line, got, tc.want)
		}
	}
}

func TestIsNotableLine(t *testing.T) {
	cases := []struct {
		line string
		want bool
	}{
		{"line 2000: filler ERROR db timeout shard 7", true},
		{"panic: runtime error: index out of range", true},
		{"Traceback (most recent call last):", true},
		{"GET /api/v1/items 503", true},
		{"connect: no such file or directory", true},
		{"permission denied (publickey)", true},
		{"request timed out after 30s", true},
		{"line 401: routine output xxxxxxxxxxxx", false},
		{"0 errors, 0 warnings", false},
		{"no errors found", false},
		{"checks: 0 failed, no failures", false},
		{"line 2000: routine output xxxxxxxxxxxx", false},
		{"build completed in 2000ms", false},
		// A 4xx/5xx number inside prose is a counter, not a status: without
		// this distinction every log line naming a tick, part or PID in that
		// range became a "notable" line and crowded the real failure out.
		{"00001 routine worker heartbeat tick 400 nothing to see here", false},
		{"00002 INFO compiling module part 500 with flags", false},
		{" 500 ", true},
		{"HTTP/1.1 404 Not Found", true},
		{"exit code 500", true},
		{"the server returned 503 for /api", true},
	}
	for _, tc := range cases {
		if got := isNotableLine(tc.line); got != tc.want {
			t.Fatalf("isNotableLine(%q) = %v, want %v", tc.line, got, tc.want)
		}
	}
}

func TestCollectNotablesCapsCountAndBytes(t *testing.T) {
	var b strings.Builder
	for i := 1; i <= 200; i++ {
		fmt.Fprintf(&b, "line %03d: ERROR failure %s\n", i, strings.Repeat("y", 30))
	}
	got := collectNotables(b.String(), 1, 200, 1024*1024)
	if len(got) != maxNotableLines {
		t.Fatalf("collected %d lines, want the %d-line cap", len(got), maxNotableLines)
	}
	for i, n := range got {
		if n.line != i+1 {
			t.Fatalf("notable %d has line %d, want file order", i, n.line)
		}
		if !strings.HasPrefix(n.rendered, fmt.Sprintf("%d: line ", i+1)) {
			t.Fatalf("notable rendered without its line number: %q", n.rendered)
		}
	}
	tiny := collectNotables(b.String(), 1, 200, 200)
	if len(tiny) >= maxNotableLines {
		t.Fatalf("200-byte cap still collected %d lines", len(tiny))
	}
	if total := notableHeaderLenOf(tiny); total > 200 {
		t.Fatalf("notable block is %d bytes, over the 200-byte cap", total)
	}
}

func notableHeaderLenOf(lines []notable) int {
	total := 0
	for _, n := range lines {
		total += len(n.rendered)
	}
	return total
}

func TestMergedLineCount(t *testing.T) {
	if got := mergedLineCount(nil); got != 0 {
		t.Fatalf("mergedLineCount(nil) = %d", got)
	}
	got := mergedLineCount([]lineRange{{1, 3}, {3, 5}, {9, 9}, {7, 8}})
	if got != 8 { // 1-5 and 7-9
		t.Fatalf("mergedLineCount = %d, want 8", got)
	}
}
