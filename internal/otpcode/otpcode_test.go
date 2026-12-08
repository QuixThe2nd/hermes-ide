package otpcode

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"unicode/utf8"
)

// caseRow is one row of the shared decision table
// (testdata/cases.json), executed identically by the Python twin
// (tests/gateway/test_unauthorized_code_capture.py).
type caseRow struct {
	Name   string `json:"name"`
	Text   string `json:"text"`
	Expect bool   `json:"expect"`
}

func sharedCases(t *testing.T) []caseRow {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join("testdata", "cases.json"))
	if err != nil {
		t.Fatalf("read shared table: %v", err)
	}
	var table struct {
		Cases []caseRow `json:"cases"`
	}
	if err := json.Unmarshal(raw, &table); err != nil {
		t.Fatalf("parse shared table: %v", err)
	}
	if len(table.Cases) == 0 {
		t.Fatal("shared table must pin at least one case")
	}
	return table.Cases
}

// TestIsCodeSharedTable pins the decision rule against the table the Python
// twin also executes: neither side may drift.
func TestIsCodeSharedTable(t *testing.T) {
	for _, row := range sharedCases(t) {
		if got := IsCode(row.Text); got != row.Expect {
			t.Errorf("%s: IsCode(%q) = %v, want %v", row.Name, row.Text, got, row.Expect)
		}
	}
}

// TestDigitRuns pins the run boundaries the table cannot show at a glance:
// 3 digits never qualify, 4 and 8 do, a 9-digit run yields no span at all
// (the code must not be part of a longer digit run).
func TestDigitRuns(t *testing.T) {
	runs := digitRuns("a 123 b 1234 c 12345678 d 123456789 e 42")
	if len(runs) != 2 {
		t.Fatalf("expected 2 qualifying runs, got %d: %v", len(runs), runs)
	}
	text := []rune("a 123 b 1234 c 12345678 d 123456789 e 42")
	if got := string(text[runs[0].start:runs[0].end]); got != "1234" {
		t.Errorf("first run = %q, want %q", got, "1234")
	}
	if got := string(text[runs[1].start:runs[1].end]); got != "12345678" {
		t.Errorf("second run = %q, want %q", got, "12345678")
	}
}

// TestDigitRunsRuneIndexed pins that spans are rune-indexed: a multibyte
// rune before the digits shifts the span by one rune, not by its byte width.
func TestDigitRunsRuneIndexed(t *testing.T) {
	runs := digitRuns("✓ 1234")
	if len(runs) != 1 || runs[0].start != 2 || runs[0].end != 6 {
		t.Fatalf("rune-indexed span = %v, want [2,6)", runs)
	}
}

// TestAsciiLower pins ASCII-only folding: non-ASCII case pairs stay
// untouched so the Go and Python twins never diverge on exotic input.
func TestAsciiLower(t *testing.T) {
	if got := asciiLower("AbZ-ÄÖß-İ"); got != "abz-ÄÖß-İ" {
		t.Errorf("asciiLower folded non-ASCII: %q", got)
	}
}

// TestSpanGap pins the window metric: 0 for overlapping or touching spans,
// the edge-to-edge distance otherwise.
func TestSpanGap(t *testing.T) {
	cases := []struct {
		a, b span
		want int
	}{
		{span{0, 4}, span{4, 8}, 0},  // touching
		{span{0, 5}, span{3, 8}, 0},  // overlapping
		{span{0, 4}, span{9, 12}, 5}, // gap of 5
		{span{9, 12}, span{0, 4}, 5}, // symmetric
	}
	for _, tc := range cases {
		if got := spanGap(tc.a, tc.b); got != tc.want {
			t.Errorf("spanGap(%v, %v) = %d, want %d", tc.a, tc.b, got, tc.want)
		}
	}
}

func readRecords(t *testing.T, path string) []Record {
	t.Helper()
	raw, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("read capture file: %v", err)
	}
	var records []Record
	for _, line := range strings.Split(strings.TrimRight(string(raw), "\n"), "\n") {
		if line == "" {
			continue
		}
		var record Record
		if err := json.Unmarshal([]byte(line), &record); err != nil {
			t.Fatalf("capture line is not valid JSON: %v", err)
		}
		records = append(records, record)
	}
	return records
}

func fileMode(t *testing.T, path string) os.FileMode {
	t.Helper()
	info, err := os.Stat(path)
	if err != nil {
		t.Fatalf("stat %s: %v", path, err)
	}
	return info.Mode().Perm()
}

// TestAppendCreatesPrivateFile pins the on-disk shape: parent dir 0700, file
// 0600, one JSON object per line.
func TestAppendCreatesPrivateFile(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "state", "captures.jsonl")
	record := Record{TS: "2026-12-08T00:00:00Z", Platform: "whatsapp", SenderID: "1", SenderName: "Eve", Text: "hello"}

	if err := Append(record, path); err != nil {
		t.Fatalf("Append: %v", err)
	}
	if got := fileMode(t, path); got != 0o600 {
		t.Errorf("capture file mode = %o, want 600", got)
	}
	if got := fileMode(t, filepath.Dir(path)); got != 0o700 {
		t.Errorf("capture dir mode = %o, want 700", got)
	}
	records := readRecords(t, path)
	if len(records) != 1 || records[0] != record {
		t.Errorf("records = %v, want [%v]", records, record)
	}
}

// TestAppendAppends pins O_APPEND behavior: a second record lands after the
// first, nothing is rewritten.
func TestAppendAppends(t *testing.T) {
	path := filepath.Join(t.TempDir(), "captures.jsonl")
	first := Record{TS: "2026-12-08T00:00:00Z", Platform: "discord", SenderID: "1", Text: "one"}
	second := Record{TS: "2026-12-08T00:01:00Z", Platform: "discord", SenderID: "2", Text: "two"}
	if err := Append(first, path); err != nil {
		t.Fatalf("Append first: %v", err)
	}
	if err := Append(second, path); err != nil {
		t.Fatalf("Append second: %v", err)
	}
	records := readRecords(t, path)
	if len(records) != 2 || records[0] != first || records[1] != second {
		t.Errorf("records = %v, want [%v %v]", records, first, second)
	}
}

// TestAppendTightensLoosePermissions pins that a pre-existing capture file
// with looser permissions is restored to 0600 on the next append.
func TestAppendTightensLoosePermissions(t *testing.T) {
	path := filepath.Join(t.TempDir(), "captures.jsonl")
	if err := os.WriteFile(path, []byte("{}\n"), 0o644); err != nil {
		t.Fatalf("seed: %v", err)
	}
	record := Record{TS: "2026-12-08T00:00:00Z", Platform: "signal", SenderID: "1", Text: "x"}
	if err := Append(record, path); err != nil {
		t.Fatalf("Append: %v", err)
	}
	if got := fileMode(t, path); got != 0o600 {
		t.Errorf("capture file mode = %o, want 600", got)
	}
}

// TestAppendCapsStoredText pins the 1000-rune cap on the persisted text
// (rune cap, so a multibyte tail is never split mid-rune).
func TestAppendCapsStoredText(t *testing.T) {
	path := filepath.Join(t.TempDir(), "captures.jsonl")
	long := strings.Repeat("é", MaxStoredTextChars+50)
	record := Record{TS: "2026-12-08T00:00:00Z", Platform: "email", SenderID: "1", Text: long}
	if err := Append(record, path); err != nil {
		t.Fatalf("Append: %v", err)
	}
	records := readRecords(t, path)
	if len(records) != 1 {
		t.Fatalf("records = %v", records)
	}
	if got := utf8.RuneCountInString(records[0].Text); got != MaxStoredTextChars {
		t.Errorf("stored text length = %d runes, want %d", got, MaxStoredTextChars)
	}
}

// TestAppendCapsFileAtMaxLines pins the 200-line cap: after 205 appends the
// file holds the newest 200 records, the oldest are gone, and the rewrite
// (temp + rename) preserves the 0600 mode.
func TestAppendCapsFileAtMaxLines(t *testing.T) {
	path := filepath.Join(t.TempDir(), "captures.jsonl")
	for i := range MaxCaptureLines + 5 {
		record := Record{
			TS:       "2026-12-08T00:00:00Z",
			Platform: "whatsapp",
			SenderID: strings.Repeat("1", 1) + string(rune('0'+i%10)),
			Text:     strings.Repeat("x", i+1), // unique per record
		}
		if err := Append(record, path); err != nil {
			t.Fatalf("Append %d: %v", i, err)
		}
	}
	records := readRecords(t, path)
	if len(records) != MaxCaptureLines {
		t.Fatalf("records = %d, want %d", len(records), MaxCaptureLines)
	}
	// The oldest 5 records (text lengths 1..5) must be dropped; the file
	// starts at text length 6 and ends at MaxCaptureLines+5.
	if got := len(records[0].Text); got != 6 {
		t.Errorf("oldest kept record text length = %d, want 6", got)
	}
	if got := len(records[len(records)-1].Text); got != MaxCaptureLines+5 {
		t.Errorf("newest record text length = %d, want %d", got, MaxCaptureLines+5)
	}
	if got := fileMode(t, path); got != 0o600 {
		t.Errorf("capture file mode after cap = %o, want 600", got)
	}
}

// TestAppendSkipsRewriteUnderCap pins that a file at or under the cap is
// left alone (no temp+rename), which keeps the append-only inode stable for
// a tailing reader.
func TestAppendSkipsRewriteUnderCap(t *testing.T) {
	path := filepath.Join(t.TempDir(), "captures.jsonl")
	record := Record{TS: "2026-12-08T00:00:00Z", Platform: "sms", SenderID: "1", Text: "x"}
	if err := Append(record, path); err != nil {
		t.Fatalf("Append: %v", err)
	}
	before, err := os.Stat(path)
	if err != nil {
		t.Fatalf("stat: %v", err)
	}
	if err := Append(record, path); err != nil {
		t.Fatalf("Append: %v", err)
	}
	after, err := os.Stat(path)
	if err != nil {
		t.Fatalf("stat: %v", err)
	}
	if os.SameFile(before, after) != true {
		t.Error("an under-cap append must not rename the capture file")
	}
}

// TestAppendEmptyLinesIgnored pins that blank lines (a truncated write, a
// hand edit) are dropped by a cap rewrite rather than counted as records.
func TestAppendEmptyLinesIgnored(t *testing.T) {
	path := filepath.Join(t.TempDir(), "captures.jsonl")
	var body strings.Builder
	for range MaxCaptureLines {
		body.WriteString("{}\n\n") // record + blank line
	}
	if err := os.WriteFile(path, []byte(body.String()), 0o600); err != nil {
		t.Fatalf("seed: %v", err)
	}
	record := Record{TS: "2026-12-08T00:00:00Z", Platform: "sms", SenderID: "1", Text: "x"}
	if err := Append(record, path); err != nil {
		t.Fatalf("Append: %v", err)
	}
	raw, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("read: %v", err)
	}
	for _, line := range strings.Split(strings.TrimRight(string(raw), "\n"), "\n") {
		if line == "" {
			t.Error("cap rewrite must drop blank lines")
		}
	}
}
