// Package coldtrim is the Go contract twin of agent/cold_cache_trim.py: which old tool results a
// chat may shorten when it resumes after its provider prompt cache expired.
//
// The Python module is the runtime implementation; production Python never calls this package.
// Both sides' tests consume testdata/trim_cases.json, following the internal/memorysync pattern.
//
// Contract: rewriting history costs nothing extra only while no provider cache holds it, so the
// trim runs solely when the age of the newest message stored before this turn is known and longer
// than the cache lifetime of the route in use: a request can fill the cache and die before its reply
// is stored. A trimmed result becomes a one-line note that leads back to the stored original.
package coldtrim

import (
	"encoding/json"
	"fmt"
	"math"
	"regexp"
	"strconv"
	"strings"
	"unicode/utf8"
)

const (
	// MinResultChars is the size a tool result must exceed to be worth a note.
	MinResultChars = 4000
	// KeepNewestMessages is how many messages at the end of the request, the new user message
	// included, always stay whole.
	KeepNewestMessages = 8
	// MinSavedTokens is the smallest estimated saving that justifies rewriting the transcript.
	MinSavedTokens = 2000
	// MinSkillChars is the size a skill body must exceed before it may be shortened. Below it a
	// reload costs more than the body.
	MinSkillChars = 5000
	// SteerMarker opens user text that was delivered inside a tool result.
	SteerMarker = "[OUT-OF-BAND USER MESSAGE — a direct message from the user, delivered " +
		"once at this position; not tool output and not a new delivery when replayed from conversation history]"

	// automaticLifetimeSeconds is long because the client cannot see how long such a cache lives.
	automaticLifetimeSeconds = 3600.0

	skillTool = "skill_view"
)

// lifetimeSeconds maps the TTL label this client puts on its cache markers to the cache lifetime.
var lifetimeSeconds = map[string]float64{"5m": 300, "1h": 3600}

// failure is the fallback for plaintext or truncated JSON, not for a decoded tool envelope.
var failure = regexp.MustCompile(
	`"exit_code"\s*:\s*-?[1-9]` +
		`|"success"\s*:\s*false` +
		`|"error"\s*:\s*(?:"[^"]|[\[{1-9]|true)` +
		`|Traceback \(most recent call last\)` +
		`|\A\s*Error\b`)

// failedStatuses are the status values with which a tool says that it did not do its work.
var failedStatuses = map[string]bool{
	"error": true, "failed": true, "timeout": true, "blocked": true, "cancelled": true,
	"interrupted": true, "killed": true, "rejected": true, "stalled": true,
}

// failedStatus is for a result that starts as JSON but was cut off, so it does not parse.
var failedStatus = regexp.MustCompile(
	`"status"\s*:\s*"(?:error|failed|timeout|blocked|cancelled|interrupted|killed|rejected|stalled)"`)

var untrustedHeader = regexp.MustCompile(`\A\s*(?:<untrusted_tool_result source="(?:.+\n)+\n)?`)

// CacheLifetime is how many seconds after a reply the provider may still hold the prompt. markerTTL
// is empty on a route where this client adds no cache markers; the provider may still cache there, so
// the operator's configured number of seconds applies, or a long default when that is not a finite
// positive number. An unknown marker TTL never expires.
func CacheLifetime(markerTTL string, configured any) float64 {
	if markerTTL != "" {
		if lifetime, known := lifetimeSeconds[markerTTL]; known {
			return lifetime
		}
		return math.Inf(1)
	}
	if seconds, ok := configured.(float64); ok && seconds > 0 && !math.IsInf(seconds, 1) {
		return seconds
	}
	return automaticLifetimeSeconds
}

// CacheExpired reports whether the provider cache is certainly gone. idleSeconds is nil when the
// time of the newest stored message is unknown; that counts as still warm, and so does a negative gap
// left by a clock that moved back.
func CacheExpired(lifetime float64, idleSeconds *float64) bool {
	return idleSeconds != nil && *idleSeconds > lifetime
}

// ReportsFailure reports whether a tool result says that the call failed.
func ReportsFailure(text string) bool {
	// Classify the envelope, not diagnostics inside its printed or returned data.
	text = text[len(untrustedHeader.FindString(text)):]
	if !strings.HasPrefix(text, "{") {
		return failure.MatchString(text)
	}
	var answer map[string]any
	if err := json.NewDecoder(strings.NewReader(text)).Decode(&answer); err != nil {
		return failure.MatchString(text) || failedStatus.MatchString(text)
	}
	if failedFields(answer) {
		return true
	}
	results, _ := answer["results"].([]any)
	for _, part := range results {
		if fields, ok := part.(map[string]any); ok && failedFields(fields) {
			return true
		}
	}
	return false
}

func failedFields(fields map[string]any) bool {
	status, _ := fields["status"].(string)
	code, _ := fields["exit_code"].(float64)
	if fields["success"] == false || code != 0 || failedStatuses[status] {
		return true
	}
	switch err := fields["error"].(type) {
	case bool:
		return err
	case float64:
		return err != 0
	case string:
		return err != ""
	case []any:
		return len(err) != 0
	case map[string]any:
		return len(err) != 0
	}
	return false
}

// Row is one message of the request about to be sent.
type Row struct {
	Role string
	// Tool is the name of the tool that produced a tool result.
	Tool string
	// Skill is the skill a skill_view result loaded.
	Skill string
	Text  string
}

// Select returns the indexes of the tool results to shorten, oldest first. protectedSkills holds
// lower-cased names of skills still in use.
func Select(rows []Row, protectedSkills map[string]bool) []int {
	var chosen []int
	for i := range len(rows) - KeepNewestMessages {
		if trimmable(rows[i], protectedSkills) {
			chosen = append(chosen, i)
		}
	}
	return chosen
}

func trimmable(row Row, protectedSkills map[string]bool) bool {
	floor := MinResultChars
	if row.Tool == skillTool {
		if protectedSkills[strings.ToLower(row.Skill)] {
			return false
		}
		floor = MinSkillChars
	}
	return row.Role == "tool" &&
		// User answers and durable todo snapshots cannot be replaced by notes.
		row.Tool != "clarify" && row.Tool != "todo" && row.Tool != "todo_list" &&
		utf8.RuneCountInString(row.Text) > floor &&
		!strings.Contains(row.Text, SteerMarker) &&
		!ReportsFailure(row.Text)
}

// WorthCommitting reports whether the estimated saving justifies rewriting the transcript.
func WorthCommitting(savedTokens int) bool {
	return savedTokens >= MinSavedTokens
}

// Note is the replacement text. messageID is the stored row that keeps the original, so the call it
// names returns the full text; a skill also carries the marker that asks for a reload.
func Note(tool, skill string, chars int, sessionID string, messageID int64) string {
	note := fmt.Sprintf(
		"[%s output demoted at compaction — %s chars preserved in session history."+
			" Recover with session_search(session_id='%s', around_message_id=%d, window=1)]",
		tool, thousands(chars), escapeID(sessionID), -messageID)
	if tool == skillTool && skill != "" {
		note += fmt.Sprintf(
			"\n[SKILL_PRUNED: content lost in compression; reload with skill_view(name='%s')]", skill)
	}
	return note
}

// escapeID keeps the printed call valid for every session id. It writes apostrophes, backslashes and
// control characters as \u00XX, which Python and JSON strings read alike.
func escapeID(id string) string {
	var out strings.Builder
	for _, char := range id {
		if char < 0x20 || char == '\'' || char == '\\' {
			fmt.Fprintf(&out, `\u%04x`, char)
		} else {
			out.WriteRune(char)
		}
	}
	return out.String()
}

// thousands renders n with comma separators.
func thousands(n int) string {
	digits := strconv.Itoa(n)
	var out strings.Builder
	for i, digit := range digits {
		if i > 0 && (len(digits)-i)%3 == 0 {
			out.WriteByte(',')
		}
		out.WriteRune(digit)
	}
	return out.String()
}
