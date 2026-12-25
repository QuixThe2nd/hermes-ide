package main

import (
	"bytes"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/QuixThe2nd/hermes-ide/internal/otpcode"
)

var fixedNow = func() time.Time {
	return time.Date(2026, 12, 8, 12, 0, 0, 0, time.UTC)
}

// argsFor builds the standard flag set pointing at path.
func argsFor(path string) []string {
	return []string{
		"--platform", "whatsapp",
		"--sender-id", "15550000001",
		"--sender-name", "Eve",
		"--file", path,
	}
}

// TestRunAppendsCodeText pins the happy path: a code-shaped stdin produces
// exit 0 and exactly one record carrying the flags, the text, and an
// ISO-8601 UTC timestamp.
func TestRunAppendsCodeText(t *testing.T) {
	path := filepath.Join(t.TempDir(), "state", "captures.jsonl")
	var stderr bytes.Buffer
	stdin := strings.NewReader("Your verification code is 482916")

	if code := run(argsFor(path), stdin, &stderr, fixedNow); code != 0 {
		t.Fatalf("run exit = %d, want 0 (stderr: %s)", code, stderr.String())
	}
	raw, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("read capture: %v", err)
	}
	lines := strings.Split(strings.TrimRight(string(raw), "\n"), "\n")
	if len(lines) != 1 {
		t.Fatalf("capture lines = %d, want 1", len(lines))
	}
	var record otpcode.Record
	if err := json.Unmarshal([]byte(lines[0]), &record); err != nil {
		t.Fatalf("record is not valid JSON: %v", err)
	}
	if record.TS != "2026-12-08T12:00:00Z" {
		t.Errorf("ts = %q, want ISO-8601 UTC", record.TS)
	}
	if record.Platform != "whatsapp" || record.SenderID != "15550000001" || record.SenderName != "Eve" {
		t.Errorf("record identity = %v", record)
	}
	if record.Text != "Your verification code is 482916" {
		t.Errorf("record text = %q", record.Text)
	}
}

// TestRunIgnoresNonCode pins the decision gate: ordinary chat on stdin exits
// 0 and creates NO file — a non-code must leave zero trace.
func TestRunIgnoresNonCode(t *testing.T) {
	path := filepath.Join(t.TempDir(), "captures.jsonl")
	var stderr bytes.Buffer
	stdin := strings.NewReader("call me at 0415 758 114")

	if code := run(argsFor(path), stdin, &stderr, fixedNow); code != 0 {
		t.Fatalf("run exit = %d, want 0", code)
	}
	if _, err := os.Stat(path); !os.IsNotExist(err) {
		t.Errorf("non-code stdin must not create the capture file (stat err = %v)", err)
	}
}

// TestRunEmptyStdin pins that empty input is a clean no-op.
func TestRunEmptyStdin(t *testing.T) {
	path := filepath.Join(t.TempDir(), "captures.jsonl")
	var stderr bytes.Buffer

	if code := run(argsFor(path), strings.NewReader(""), &stderr, fixedNow); code != 0 {
		t.Fatalf("run exit = %d, want 0", code)
	}
	if _, err := os.Stat(path); !os.IsNotExist(err) {
		t.Errorf("empty stdin must not create the capture file")
	}
}

// TestRunRequiresFile pins exit 2 when --file is missing.
func TestRunRequiresFile(t *testing.T) {
	var stderr bytes.Buffer
	args := []string{"--platform", "whatsapp", "--sender-id", "1"}
	if code := run(args, strings.NewReader("code 1234"), &stderr, fixedNow); code != 2 {
		t.Fatalf("run exit = %d, want 2", code)
	}
	if !strings.Contains(stderr.String(), "--file") {
		t.Errorf("stderr should name the missing flag, got %q", stderr.String())
	}
}

// TestRunIOError pins exit 1 when the capture path is unwritable (the
// Python bridge swallows this; the process must still report it).
func TestRunIOError(t *testing.T) {
	blocked := filepath.Join(t.TempDir(), "not-a-dir")
	if err := os.WriteFile(blocked, []byte("x"), 0o600); err != nil {
		t.Fatalf("seed blocker: %v", err)
	}
	path := filepath.Join(blocked, "captures.jsonl")
	var stderr bytes.Buffer
	stdin := strings.NewReader("Your verification code is 482916")

	if code := run(argsFor(path), stdin, &stderr, fixedNow); code != 1 {
		t.Fatalf("run exit = %d, want 1", code)
	}
	if stderr.Len() == 0 {
		t.Error("an I/O failure must say so on stderr")
	}
}

// TestRunTwoInvocationsAppend pins the append contract across processes:
// two runs produce two lines, oldest first.
func TestRunTwoInvocationsAppend(t *testing.T) {
	path := filepath.Join(t.TempDir(), "captures.jsonl")
	var stderr bytes.Buffer

	if code := run(argsFor(path), strings.NewReader("Your verification code is 111111"), &stderr, fixedNow); code != 0 {
		t.Fatalf("first run exit = %d", code)
	}
	if code := run(argsFor(path), strings.NewReader("login code 222222"), &stderr, fixedNow); code != 0 {
		t.Fatalf("second run exit = %d", code)
	}
	raw, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("read capture: %v", err)
	}
	lines := strings.Split(strings.TrimRight(string(raw), "\n"), "\n")
	if len(lines) != 2 {
		t.Fatalf("capture lines = %d, want 2", len(lines))
	}
	if !strings.Contains(lines[0], "111111") || !strings.Contains(lines[1], "222222") {
		t.Errorf("append order = %v", lines)
	}
}
