// Package otpcode decides whether a dropped unauthorized DM looks like a
// one-time verification-code message and appends a private copy of it to a
// local JSONL capture file.
//
// Why this exists: when the gateway runs with an allowlist
// (unauthorized_dm_behavior: ignore), a stranger's DM is dropped silently —
// the sender must never learn the bot exists. But a recurring real-world
// accident is a user (or a family member) handing the bot's own number to a
// service that then texts a login/2FA code: the message is dropped, the
// owner is locked out, and nothing anywhere records what arrived. The
// capture file gives the owner a recovery path without changing the drop:
// no reply, no pairing state, no log-line changes.
//
// Decision contract (shared with the Python twin gateway/otp_capture.py and
// pinned on BOTH sides by testdata/cases.json):
//
//	IsCode(text) is true iff
//	  - text is at most MaxTextChars runes (a code message is short; long
//	    messages are chat), and
//	  - text contains a run of MinDigits..MaxDigits ASCII digits that is not
//	    part of a longer digit run (a 9+ digit run is an id/reference, not a
//	    code), and
//	  - a code keyword (case-insensitive, ASCII-folded) occurs within
//	    KeywordWindowChars runes of that digit run.
//
// The keyword window is measured as the gap between the two spans: the
// distance between the nearest edges, 0 when they overlap or touch.
//
// Case folding is ASCII-only on purpose: strings.ToLower and Python's
// str.lower disagree on a handful of non-ASCII runes (e.g. U+0130), and the
// twins must answer identically for every input. All keywords are ASCII, so
// ASCII folding loses nothing.
package otpcode

import (
	"bufio"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"unicode/utf8"
)

const (
	// MaxTextChars bounds the whole message: codes arrive in short texts.
	MaxTextChars = 600
	// MinDigits / MaxDigits bound the digit run that counts as a code.
	MinDigits = 4
	MaxDigits = 8
	// KeywordWindowChars is how far a keyword may sit from the digit run.
	KeywordWindowChars = 120
	// MaxStoredTextChars caps the text persisted per record.
	MaxStoredTextChars = 1000
	// MaxCaptureLines caps the capture file; the oldest lines are dropped.
	MaxCaptureLines = 200
)

// keywords are matched case-insensitively after ASCII folding. Substring
// matching is intentional: "passcode" contains "code", "confirmation"
// contains "confirm", and both are genuine code-message markers.
var keywords = []string{
	"code", "verification", "verify", "otp", "2fa",
	"one-time", "one time", "login", "passcode", "confirm",
}

// span is a half-open rune-index range [start, end) into the text.
type span struct {
	start int
	end   int
}

// asciiLower folds ASCII A-Z to a-z and leaves every other rune untouched.
func asciiLower(text string) string {
	return strings.Map(func(r rune) rune {
		if r >= 'A' && r <= 'Z' {
			return r + ('a' - 'A')
		}
		return r
	}, text)
}

// digitRuns returns the spans of maximal ASCII digit runs whose length is
// within [MinDigits, MaxDigits]. A run longer than MaxDigits yields no span
// at all: the code must not be part of a longer digit run.
func digitRuns(text string) []span {
	var runs []span
	start := -1
	pos := 0
	flush := func(end int) {
		if start >= 0 {
			if length := end - start; length >= MinDigits && length <= MaxDigits {
				runs = append(runs, span{start: start, end: end})
			}
			start = -1
		}
	}
	for _, r := range text {
		if r >= '0' && r <= '9' {
			if start < 0 {
				start = pos
			}
		} else {
			flush(pos)
		}
		pos++
	}
	flush(pos)
	return runs
}

// keywordSpans returns every occurrence of every keyword in the (already
// ASCII-folded) text, as rune-index spans.
func keywordSpans(lowered string) []span {
	var spans []span
	for _, kw := range keywords {
		offset := 0
		for {
			idx := strings.Index(lowered[offset:], kw)
			if idx < 0 {
				break
			}
			// strings.Index counts bytes; convert to rune indices so the
			// window arithmetic matches the digit spans exactly.
			start := utf8.RuneCountInString(lowered[:offset+idx])
			spans = append(spans, span{start: start, end: start + utf8.RuneCountInString(kw)})
			offset += idx + len(kw)
		}
	}
	return spans
}

// spanGap is the distance between the nearest edges of two spans: 0 when
// they overlap or touch, else the rune count of the gap between them.
func spanGap(a, b span) int {
	if a.start > b.end || b.start > a.end {
		if a.start > b.end {
			return a.start - b.end
		}
		return b.start - a.end
	}
	return 0
}

// IsCode reports whether text looks like a one-time verification-code
// message. The contract is pinned by testdata/cases.json on both twins.
func IsCode(text string) bool {
	if text == "" || utf8.RuneCountInString(text) > MaxTextChars {
		return false
	}
	runs := digitRuns(text)
	if len(runs) == 0 {
		return false
	}
	lowered := asciiLower(text)
	spans := keywordSpans(lowered)
	for _, run := range runs {
		for _, kw := range spans {
			if spanGap(run, kw) <= KeywordWindowChars {
				return true
			}
		}
	}
	return false
}

// Record is one captured message, one JSON object per line in the file.
type Record struct {
	TS         string `json:"ts"`
	Platform   string `json:"platform"`
	SenderID   string `json:"sender_id"`
	SenderName string `json:"sender_name"`
	Text       string `json:"text"`
}

// Append persists one record to the JSONL capture file at path.
//
// The file is created 0600 and appended with O_APPEND (a reader tailing the
// file never sees a torn line); the parent directory is created 0700 when
// missing. A pre-existing file with looser permissions is tightened to 0600
// — the content is a stranger's message and stays owner-only.
//
// After the append the file is capped at MaxCaptureLines by rewriting it via
// a temp file + rename in the SAME directory (atomic on POSIX; the rename
// cannot straddle filesystems), keeping the newest lines. The rewrite
// preserves the 0600 mode.
//
// record.Text is capped at MaxStoredTextChars runes before writing.
func Append(record Record, path string) error {
	if text := []rune(record.Text); len(text) > MaxStoredTextChars {
		record.Text = string(text[:MaxStoredTextChars])
	}
	line, err := json.Marshal(record)
	if err != nil {
		return err
	}
	dir := filepath.Dir(path)
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return err
	}
	file, err := os.OpenFile(path, os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o600)
	if err != nil {
		return err
	}
	if err := file.Chmod(0o600); err != nil {
		file.Close()
		return err
	}
	if _, err := file.Write(append(line, '\n')); err != nil {
		file.Close()
		return err
	}
	if err := file.Close(); err != nil {
		return err
	}
	return capLines(path, MaxCaptureLines)
}

// capLines rewrites the capture file keeping only its newest limit lines
// when it has grown past limit. The rewrite goes through a temp file and an
// atomic rename inside the same directory.
func capLines(path string, limit int) error {
	file, err := os.Open(path)
	if err != nil {
		return err
	}
	var lines []string
	scanner := bufio.NewScanner(file)
	// Lines are JSON records of at most ~MaxStoredTextChars; the buffer only
	// needs to survive a hand-edited file, not arbitrary input.
	scanner.Buffer(make([]byte, 0, 64*1024), 4*1024*1024)
	for scanner.Scan() {
		if text := scanner.Text(); text != "" {
			lines = append(lines, text)
		}
	}
	if err := scanner.Err(); err != nil {
		file.Close()
		return err
	}
	if err := file.Close(); err != nil {
		return err
	}
	if len(lines) <= limit {
		return nil
	}
	lines = lines[len(lines)-limit:]
	tmp, err := os.CreateTemp(filepath.Dir(path), ".otpcapture-*")
	if err != nil {
		return err
	}
	tmpName := tmp.Name()
	if err := tmp.Chmod(0o600); err != nil {
		tmp.Close()
		os.Remove(tmpName)
		return err
	}
	writer := bufio.NewWriter(tmp)
	for _, line := range lines {
		if _, err := writer.WriteString(line + "\n"); err != nil {
			tmp.Close()
			os.Remove(tmpName)
			return err
		}
	}
	if err := writer.Flush(); err != nil {
		tmp.Close()
		os.Remove(tmpName)
		return err
	}
	if err := tmp.Close(); err != nil {
		os.Remove(tmpName)
		return err
	}
	return os.Rename(tmpName, path)
}
