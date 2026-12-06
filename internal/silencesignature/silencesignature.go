// Package silencesignature suppresses an autonomous-lane (cron, webhook)
// final response that ends with the [SILENT] control line when only
// signature-only lines (the 🚬 canary, rule lines, blank padding) follow it.
// It is the Go twin of gateway/response_filters.py::is_autonomous_silence_response
// — same markers, same prefix rule, same trailing-signature trim — independently
// tested. Production Python never calls it; it exists so the matcher has a
// second, line-balance-accounted implementation.
//
// Rules (shared with the Python twin):
//   - Whole-response, first-line and last-line comparisons use the exact
//     marker set below, canonicalized (case and whitespace folding, edge
//     Unicode P* stripping with square brackets kept structural).
//   - The bracketed markers also drive a prefix rule: a response opening with
//     "[SILENT]" suppresses even when prose follows on the same line.
//   - Before the edge comparison, trailing signature-only lines (non-empty
//     lines with no Unicode L* or N* character) are dropped from the non-blank
//     line list, only while more than one line remains. The first line is
//     never trimmed, and a bare 🚬 response is never silence.
package silencesignature

import (
	"strings"
	"unicode"
	"unicode/utf8"
)

// liveSilentMarkers is the exact whole-response marker set, mirroring
// LIVE_GATEWAY_SILENT_MARKERS in the Python twin. zh-Hans is the only
// non-English locale shipped, which is where the list stops.
var liveSilentMarkers = map[string]bool{
	"[SILENT]": true,
	"SILENT":   true,
	"NO_REPLY": true,
	"NO REPLY": true,
	"[静默]":     true,
	"静默":       true,
	"[沉默]":     true,
	"沉默":       true,
}

// bracketedSilentMarkers drive the autonomous lane's prefix rule. Derived
// from the set above so a new marker cannot be added to one rule and
// forgotten in the other.
var bracketedSilentMarkers = func() []string {
	var out []string
	for m := range liveSilentMarkers {
		if strings.HasPrefix(m, "[") {
			out = append(out, m)
		}
	}
	return out
}()

// Longer than any marker could plausibly be, even with stray punctuation.
// The Python twin measures in code points, so this is a rune count, not bytes.
const markerLengthCap = 64

// isEdgePunctuation reports whether ch is stray edge punctuation. Square
// brackets stay structural so malformed "[SILENT" cannot become "SILENT".
func isEdgePunctuation(r rune) bool {
	return r != '[' && r != ']' && unicode.Is(unicode.P, r)
}

// stripEdgeSilencePunctuation strips stray edge punctuation (".NO_REPLY",
// "*NO_REPLY*") without erasing marker structure.
func stripEdgeSilencePunctuation(s string) string {
	rs := []rune(s)
	start, end := 0, len(rs)
	for start < end && isEdgePunctuation(rs[start]) {
		start++
	}
	for end > start && isEdgePunctuation(rs[end-1]) {
		end--
	}
	return strings.TrimSpace(string(rs[start:end]))
}

// canonicalSilenceCandidate folds case and whitespace the way the Python
// twin's _canonical_silence_candidate does.
func canonicalSilenceCandidate(s string) string {
	return strings.Join(strings.Fields(strings.ToUpper(strings.TrimSpace(s))), " ")
}

// canonicalSilenceCandidates returns the canonical forms of a short
// marker-sized response, or nil when it is not a candidate at all.
func canonicalSilenceCandidates(s string) []string {
	stripped := strings.TrimSpace(s)
	if stripped == "" || utf8.RuneCountInString(stripped) > markerLengthCap {
		return nil
	}
	depunctuated := stripEdgeSilencePunctuation(stripped)
	forms := []string{stripped}
	if depunctuated != stripped {
		forms = append(forms, depunctuated)
	}
	out := make([]string, 0, len(forms))
	for _, f := range forms {
		out = append(out, canonicalSilenceCandidate(f))
	}
	return out
}

// IsIntentionalSilence reports whether response is exactly a silence marker —
// the interactive-lane rule, twinned so the autonomous rule can share the
// same candidate machinery. Prose merely mentioning a marker is not silence.
func IsIntentionalSilence(response string) bool {
	for _, c := range canonicalSilenceCandidates(response) {
		if liveSilentMarkers[c] {
			return true
		}
	}
	return false
}

// splitNonBlankLines splits on line boundaries and keeps only non-blank
// lines, mirroring the Python twin's list comprehension over splitlines().
func splitNonBlankLines(s string) []string {
	s = strings.ReplaceAll(s, "\r\n", "\n")
	s = strings.ReplaceAll(s, "\r", "\n")
	var lines []string
	for _, ln := range strings.Split(s, "\n") {
		if strings.TrimSpace(ln) != "" {
			lines = append(lines, ln)
		}
	}
	return lines
}

// isSignatureOnlyLine reports whether line is a non-empty line with no letter
// or digit (Unicode L*/N*) — e.g. the 🚬 canary or a "---" rule. Real prose
// after the token contains alphanumerics and never qualifies.
func isSignatureOnlyLine(line string) bool {
	if strings.TrimSpace(line) == "" {
		return false
	}
	for _, r := range line {
		if unicode.Is(unicode.L, r) || unicode.Is(unicode.N, r) {
			return false
		}
	}
	return true
}

// markerWithTrailingSignature reports whether line is a marker followed on
// the SAME line by only a signature suffix ("[SILENT] 🚬"). It walks back
// over runes that are neither letters, digits, nor the closing bracket, then
// requires what remains to be an exact marker. A sentence that merely ends in
// the token ("…goes out silent. [SILENT] 🚬") keeps its words on the left and
// is NOT a marker line; it is delivered like any other prose.
func markerWithTrailingSignature(line string) bool {
	core := []rune(strings.TrimSpace(line))
	i := len(core)
	for i > 0 && core[i-1] != ']' && !unicode.IsLetter(core[i-1]) && !unicode.IsDigit(core[i-1]) {
		i--
	}
	trimmed := strings.TrimRightFunc(string(core[:i]), unicode.IsSpace)
	return trimmed != "" && trimmed != string(core) && IsIntentionalSilence(trimmed)
}

// IsAutonomousSilence is the loose silence matcher for autonomous lanes
// (cron, webhook), twinned from the Python is_autonomous_silence_response.
// Unlike the interactive exact rule it also suppresses when a marker sits on
// its own first/last line or opens the response; trailing signature-only
// lines are dropped before the last-line comparison so a "[SILENT]" control
// line followed only by the canary is still recognized. A token buried
// mid-sentence is still delivered.
func IsAutonomousSilence(response string) bool {
	stripped := strings.TrimSpace(response)
	if stripped == "" {
		return false
	}
	lines := splitNonBlankLines(stripped)
	// Drop trailing signature-only lines so the [SILENT] control line above
	// them still counts as the last line. Only the tail is trimmed and only
	// while more than one line remains, so the first-line rule and a bare 🚬
	// response are unaffected.
	for len(lines) > 1 && isSignatureOnlyLine(lines[len(lines)-1]) {
		lines = lines[:len(lines)-1]
	}
	upper := strings.ToUpper(stripped)
	for _, m := range bracketedSilentMarkers {
		if strings.HasPrefix(upper, m) {
			return true
		}
	}
	for _, c := range []string{stripped, lines[0], lines[len(lines)-1]} {
		if IsIntentionalSilence(c) || markerWithTrailingSignature(c) {
			return true
		}
	}
	return false
}
