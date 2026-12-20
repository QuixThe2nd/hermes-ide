// Package retrybackoff is the Go twin of the retry/backoff decision core in
// agent/retry_utils.py plus the wait-and-surface choice of
// agent/turn_recovery.py::compute_error_backoff. Every API retry — the
// conversation loop, the credential pool's cooldown, batch runs — must agree
// on how long to wait (Retry-After first, jittered exponential backoff
// otherwise, the adaptive Z.AI overload schedule for coding-plan 429s) and
// on whether the wait surfaces to the user immediately or stays buffered
// until every retry fails. This is the canonical statement of that
// contract; the Python module is what the runtime executes (deployments
// carry no Go toolchain, the same arrangement as every other internal/*
// twin). cmd/retrybackoff is the executable form: the Python contract test
// (tests/agent/test_retry_backoff_go_contract.py) builds it and asserts
// identical answers for every shared-table record in
// testdata/retrybackoff_cases.json; the Go tests run the same table as a
// second cross-check. Production Python never shells out to it.
//
// Contract (shared with the Python twin):
//
//   - parse_retry_after_seconds accepts a numeric value, a numeric string,
//     a headers mapping (both casings tried), or an RFC 7231 HTTP-date; the
//     result is clamped at 0.0, None when absent/unparseable. Bools are
//     None (never coerced to 1.0).
//   - compute_error_backoff respects Retry-After on EVERY retryable error,
//     not just 429s: header first, then the structured body field
//     (error.retry_after nested, or top-level retry_after), capped at 600s
//     (Anthropic Tier 1 buckets reset in ~171s, so a 120s cap re-tripped
//     the limit, #26293). A zero/expired cooldown is treated as absent so
//     the loop never hot-loops the provider.
//   - jittered_backoff is min(base·2^(attempt-1), max) plus uniform jitter
//     in [0, jitter_ratio·delay]; attempt is 1-based, exponent saturates at
//     63, a non-positive base saturates at max_delay. The twin pins the
//     deterministic base and the jitter bounds (the draw itself is random).
//   - The Z.AI Coding GLM-5.2 overload shape is narrow on purpose (429 +
//     code 1305 / "temporarily overloaded" + the coding endpoint + glm-5.2)
//     so ordinary quota 429s still fail fast. Adaptive policy: short
//     retries keep the default wait, then 30→60→90→120s with light jitter,
//     index-clamped at the last entry.
//   - Surface rule: adaptive waits surface only on the long Z.AI policy;
//     non-adaptive waits surface only when the applied Retry-After exceeds
//     60s (a 5xx Retry-After can reach the 600s cap; buffering that would
//     leave the user silent for minutes). Everything else buffers.
//   - zai_coding_overload_retry_ceiling = short_attempts + 4 + 1: the loop
//     gives up when retry_count >= ceiling BEFORE computing that attempt's
//     backoff.
//   - Free-text reset grammars are tried in table order — quotaResetDelay
//     (ms|s) beats an explicit "retry after Ns", which beats the
//     resets_in_seconds field, which beats "resets in 4hr 5min": a body
//     carrying both describes a short throttle inside a long quota window.
//   - The rate-limit extended window (the retry storm fix, see
//     agent/transport_retry.py): once a turn's regular retries end on a 429,
//     the turn keeps waiting inside agent.rate_limit_retry_window_seconds
//     (default a week) measured from the FIRST rate-limit failure. A
//     provider-stated reset time (resets_at − wall-clock now, precomputed by
//     the caller) IS the wait — never clamped at the regular retry's 600s
//     Retry-After cap, floored at the 1s base quantum so a sub-second hint
//     cannot hot-loop the provider — and the doubling schedule 1→2→4→…→600s
//     applies when the provider stated none; every wait is clamped to the
//     remaining window. RateLimitWait refuses (no reset table / window
//     spent) when the window is disabled or exhausted — the caller then ends
//     the turn exactly as before (max-retries exhaustion). window <= 0 is
//     the legacy fast-fail.
//   - Window bookkeeping (RateLimitNext / TransportNext /
//     NoteRateLimitFailure) mirrors next_rate_limit_retry /
//     next_transport_retry / note_rate_limit_failure: the per-turn
//     deadline is stamped from the FIRST qualifying failure, the
//     attempts counter increments per scheduled wait, and a closed
//     table answers nil. ExtendedKind pins the precedence between the
//     two tables: rate-limit first, transport second.
//     ParseAbsoluteTimestamp / ProviderResetSeconds mirror the reset_at
//     extraction (epoch s, epoch ms, ISO-8601).
//   - RetryWindowSeconds mirrors retry_utils.retry_window_seconds: the
//     defensive read of an agent retry-window attribute. A callable is
//     invoked once; anything that does not coerce to a finite float
//     reads as 0.0 — a disabled window — so the scheduler and the
//     exhausted-copy paths name the window when they can and never
//     crash when they can't.
package retrybackoff

import (
	"errors"
	"fmt"
	"math"
	"regexp"
	"strconv"
	"strings"
	"time"
)

// ZaiLongBackoff mirrors _ZAI_CODING_OVERLOAD_LONG_BACKOFF; ZaiShortAttempts
// mirrors _ZAI_CODING_OVERLOAD_SHORT_ATTEMPTS (shared by the adaptive policy
// and the retry ceiling so the two cannot silently desync).
var ZaiLongBackoff = []float64{30, 60, 90, 120}

const ZaiShortAttempts = 3

// ZaiCodingEndpoint is the substring the matcher requires in base_url.
const ZaiCodingEndpoint = "api.z.ai/api/coding/paas/v4"

// ZaiModel is the substring the matcher requires in model.
const ZaiModel = "glm-5.2"

// RetryAfterCap is the compute_error_backoff ceiling on Retry-After (#26293).
const RetryAfterCap = 600.0

// DefaultBaseDelay / DefaultMaxDelay mirror compute_error_backoff's defaults.
const (
	DefaultBaseDelay = 2.0
	DefaultMaxDelay  = 60.0
)

// Surface values for ComputeWaitSurface.
const (
	SurfaceEmit   = "emit"
	SurfaceBuffer = "buffer"
)

// RateLimitBaseDelay / RateLimitMaxDelay mirror the extended-window
// doubling schedule bounds (1→2→4→…→512→600s; the base quantum is also the
// floor under a provider-stated reset, so a sub-second hint cannot
// hot-loop the provider).
const (
	RateLimitBaseDelay = 1.0
	RateLimitMaxDelay  = 600.0
)

// RateLimitWait refusal reasons, mirrored as the ValueError text of the
// Python twin's schedule_rate_limit_wait.
var (
	ErrNoResetTable = errors.New("no reset table")
	ErrWindowSpent  = errors.New("rate-limit retry window spent")
)

// ParseRetryAfter mirrors parse_retry_after_seconds against a fixed clock
// (the caller supplies now; the Python twin pins datetime under test). raw
// may be nil, bool, a JSON number, a string, or a headers mapping.
func ParseRetryAfter(raw any, now time.Time) *float64 {
	switch t := raw.(type) {
	case nil:
		return nil
	case bool:
		return nil
	case float64:
		return clampNonNegative(t)
	case int:
		return clampNonNegative(float64(t))
	case map[string]any:
		v, ok := t["Retry-After"]
		if !ok || v == nil {
			v = t["retry-after"]
		}
		return ParseRetryAfter(v, now)
	case string:
		return parseRetryAfterString(t, now)
	default:
		return nil
	}
}

func clampNonNegative(v float64) *float64 {
	if v < 0 {
		v = 0
	}
	return &v
}

func parseRetryAfterString(text string, now time.Time) *float64 {
	text = strings.TrimSpace(text)
	if text == "" {
		return nil
	}
	if f, err := strconv.ParseFloat(text, 64); err == nil {
		return clampNonNegative(f)
	}
	// RFC 7231 HTTP-date: seconds until that instant, clamped at 0.
	when, ok := parseHTTPDate(text)
	if !ok {
		return nil
	}
	return clampNonNegative(when.Sub(now).Seconds())
}

// parseHTTPDate covers the RFC 2822 IMF-fixdate forms
// parsedate_to_datetime accepts for Retry-After values ("...GMT" and
// numeric offsets).
func parseHTTPDate(text string) (time.Time, bool) {
	for _, layout := range []string{time.RFC1123, time.RFC1123Z} {
		if when, err := time.Parse(layout, text); err == nil {
			return when.UTC(), true
		}
	}
	return time.Time{}, false
}

// JitteredBase mirrors the deterministic core of jittered_backoff (the
// Python twin reads it with jitter_ratio=0, where the draw is exactly the
// base). attempt is 1-based.
func JitteredBase(attempt int, baseDelay, maxDelay float64) float64 {
	exponent := attempt - 1
	if exponent < 0 {
		exponent = 0
	}
	if exponent >= 63 || baseDelay <= 0 {
		return maxDelay
	}
	return math.Min(baseDelay*math.Pow(2, float64(exponent)), maxDelay)
}

// JitterBounds mirrors the envelope of jittered_backoff's uniform draw:
// [base, base·(1+jitter_ratio)].
func JitterBounds(attempt int, baseDelay, maxDelay, jitterRatio float64) (lo, hi float64) {
	lo = JitteredBase(attempt, baseDelay, maxDelay)
	return lo, lo * (1 + jitterRatio)
}

// ZaiOverload mirrors is_zai_coding_overload_error against the flattened
// error text: 429 + the coding endpoint + glm-5.2 + (code 1305 or
// "temporarily overloaded").
func ZaiOverload(baseURL, model string, statusCode int, text string) bool {
	return statusCode == 429 &&
		strings.Contains(strings.ToLower(baseURL), ZaiCodingEndpoint) &&
		strings.Contains(strings.ToLower(model), ZaiModel) &&
		(strings.Contains(text, "1305") || strings.Contains(text, "temporarily overloaded"))
}

// AdaptivePolicy mirrors adaptive_rate_limit_backoff with the jitter draw
// pinned to its base (the Python contract patches jittered_backoff to the
// identity for these rows). attempt is 1-based; empty policy means "not a
// Z.AI coding overload: keep the default wait".
func AdaptivePolicy(attempt int, zai bool, shortAttempts int, defaultWait float64) (wait float64, policy string) {
	if !zai {
		return defaultWait, ""
	}
	if attempt <= shortAttempts {
		return defaultWait, "zai_coding_overload_short"
	}
	idx := attempt - shortAttempts - 1
	if idx > len(ZaiLongBackoff)-1 {
		idx = len(ZaiLongBackoff) - 1
	}
	return ZaiLongBackoff[idx], "zai_coding_overload_long"
}

// ZaiCeiling mirrors zai_coding_overload_retry_ceiling: one past the last
// long entry, because the loop gives up when retry_count >= ceiling BEFORE
// computing the attempt's backoff.
func ZaiCeiling(shortAttempts int) int {
	return shortAttempts + len(ZaiLongBackoff) + 1
}

// FormatResetWindow mirrors format_reset_window: "~9h" / "~45 min" for chat
// copy naming when a quota window reopens (ceilinged).
func FormatResetWindow(seconds float64) string {
	s := int(seconds)
	if s >= 3600 {
		return "~" + strconv.Itoa((s+3599)/3600) + "h"
	}
	return "~" + strconv.Itoa((s+59)/60) + " min"
}
func ComputeWaitSurface(retryCount int, retryAfter *float64, rateLimited, zai bool) (wait float64, surface string) {
	applied := applyRetryAfter(retryAfter)
	if applied != nil {
		wait = *applied
	} else {
		wait = JitteredBase(retryCount, DefaultBaseDelay, DefaultMaxDelay)
	}
	adaptive := rateLimited || zai
	policy := ""
	if adaptive && applied == nil {
		wait, policy = AdaptivePolicy(retryCount, zai, ZaiShortAttempts, wait)
	}
	if adaptive {
		// Adaptive waits surface only on the long Z.AI policy — a long
		// Retry-After inside an adaptive turn still buffers (the Python
		// twin pins this asymmetry on purpose).
		if policy == "zai_coding_overload_long" {
			return wait, SurfaceEmit
		}
		return wait, SurfaceBuffer
	}
	if applied != nil && *applied > 60 {
		// A 5xx Retry-After can reach the 600s cap; buffering that wait
		// would leave the user silent for minutes.
		return wait, SurfaceEmit
	}
	return wait, SurfaceBuffer
}

var (
	quotaResetDelayRe = regexp.MustCompile(`(?i)quotaResetDelay[:\s"]+(\d+(?:\.\d+)?)(ms|s)`)
	resetsInRe        = regexp.MustCompile(`(?i)resets?\s+in\s+` +
		`(?:(\d+(?:\.\d+)?)\s*(?:h|hr|hrs|hour|hours)\b\s*)?` +
		`(?:(\d+(?:\.\d+)?)\s*(?:m|min|mins|minute|minutes)\b\s*)?` +
		`(?:(\d+(?:\.\d+)?)\s*(?:s|sec|secs|second|seconds)\b)?`)
	retryAfterSecondsRe  = regexp.MustCompile(`(?i)retry\s+(?:after\s+)?(\d+(?:\.\d+)?)\s*(?:sec|secs|seconds|s\b)`)
	resetsInSecondsField = regexp.MustCompile(`(?i)resets_in_seconds\W{1,4}(\d+(?:\.\d+)?)`)
)

// ResetDelayFromMessage mirrors reset_delay_from_message: the first grammar
// in table order that yields a value wins (quotaResetDelay beats an
// explicit "retry after Ns" — a body carrying both describes a short
// throttle inside a long quota window).
func ResetDelayFromMessage(message string) *float64 {
	if message == "" {
		return nil
	}
	if m := quotaResetDelayRe.FindStringSubmatch(message); m != nil {
		v, _ := strconv.ParseFloat(m[1], 64)
		if strings.EqualFold(m[2], "ms") {
			v /= 1000
		}
		return &v
	}
	if m := retryAfterSecondsRe.FindStringSubmatch(message); m != nil {
		v, _ := strconv.ParseFloat(m[1], 64)
		return &v
	}
	if m := resetsInSecondsField.FindStringSubmatch(message); m != nil {
		v, _ := strconv.ParseFloat(m[1], 64)
		return &v
	}
	if m := resetsInRe.FindStringSubmatch(message); m != nil {
		if m[1] == "" && m[2] == "" && m[3] == "" {
			return nil // "resets in" with no unit-bearing number
		}
		total := 0.0
		for i, mult := range []float64{3600, 60, 1} {
			if m[i+1] != "" {
				v, _ := strconv.ParseFloat(m[i+1], 64)
				total += v * mult
			}
		}
		return &total
	}
	return nil
}

// applyRetryAfter mirrors the consumer's post-processing: cap at 600s, and a
// zero/expired cooldown is treated as absent (never hot-loop the provider).
func applyRetryAfter(ra *float64) *float64 {
	if ra == nil {
		return nil
	}
	v := math.Min(*ra, RetryAfterCap)
	if v <= 0 {
		return nil
	}
	return &v
}

// RateLimitWait mirrors transport_retry.schedule_rate_limit_wait: the wait
// for the next extended-window rate-limit retry. resetAfter is the seconds
// until the provider's stated reset (nil when the error carried none);
// window is the configured window in seconds and remaining the window time
// left from the first rate-limit failure. A stated reset IS the wait —
// never capped at 600s, floored at RateLimitBaseDelay so a sub-second hint
// cannot hot-loop the provider — and every wait is clamped to the
// remaining window. attempt is 1-based.
func RateLimitWait(attempt int, resetAfter *float64, window, remaining float64) (float64, error) {
	if window <= 0 {
		return 0, ErrNoResetTable
	}
	if remaining <= 0 {
		return 0, ErrWindowSpent
	}
	wait := JitteredBase(attempt, RateLimitBaseDelay, RateLimitMaxDelay)
	if resetAfter != nil {
		wait = math.Max(*resetAfter, RateLimitBaseDelay)
	}
	return math.Min(wait, remaining), nil
}

// FormatDurationCompact mirrors usage_pricing.format_duration_compact:
// "58s" / "58m" / "1h 1m" / "1.5d". Go's %.0f ties-to-even rounding matches
// the Python twin's f-string formatting.
func FormatDurationCompact(seconds float64) string {
	if seconds < 60 {
		return fmt.Sprintf("%.0fs", seconds)
	}
	minutes := seconds / 60
	if minutes < 60 {
		return fmt.Sprintf("%.0fm", minutes)
	}
	hours := minutes / 60
	if hours < 24 {
		remainingMin := int(math.Mod(minutes, 60))
		if remainingMin != 0 {
			return fmt.Sprintf("%dh %dm", int(hours), remainingMin)
		}
		return fmt.Sprintf("%dh", int(hours))
	}
	return fmt.Sprintf("%.1fd", hours/24)
}

// RateLimitStatus mirrors transport_retry.rate_limit_status_line: the
// single visible line per extended wait.
func RateLimitStatus(resetHint string, wait float64) string {
	suffix := ""
	if trimmed := strings.TrimSpace(resetHint); trimmed != "" {
		suffix = " Resets in " + trimmed + "."
	}
	return fmt.Sprintf("Rate limited.%s Retrying in %s.", suffix, FormatDurationCompact(wait))
}

// FailoverReason values the extended windows key on (the Python enum's
// string values; agent/error_classifier.py).
const (
	ReasonRateLimit   = "rate_limit"
	ReasonOverloaded  = "overloaded"
	ReasonServerError = "server_error"
	ReasonTimeout     = "timeout"
)

// IsRateLimitRetryClassified mirrors is_rate_limit_retry_classified: only a
// retryable 429 with the rate_limit verdict qualifies — overloaded stays in
// the transport window; auth and billing verdicts never earn waits.
func IsRateLimitRetryClassified(statusCode int, reason string, retryable bool) bool {
	return statusCode == 429 && reason == ReasonRateLimit && retryable
}

// IsTransportRetryClassified mirrors is_transport_retry_classified:
// transient infrastructure verdicts only (timeout / server_error /
// overloaded), and only when retryable.
func IsTransportRetryClassified(reason string, retryable bool) bool {
	if !retryable {
		return false
	}
	switch reason {
	case ReasonTimeout, ReasonServerError, ReasonOverloaded:
		return true
	}
	return false
}

// TransportBaseDelay / TransportMaxDelay mirror the transport window's
// capped backoff bounds; the window defaults mirror
// DEFAULT_TRANSPORT_RETRY_WINDOW_SECONDS / DEFAULT_RATE_LIMIT_RETRY_WINDOW_SECONDS.
const (
	TransportBaseDelay = 5.0
	TransportMaxDelay  = 120.0

	DefaultTransportRetryWindowSeconds = 1500.0
	DefaultRateLimitRetryWindowSeconds = 604800.0
)

// RateLimitNext mirrors next_rate_limit_retry: the wait for the turn's next
// extended rate-limit attempt plus the updated bookkeeping. The deadline is
// stamped from the first consult that finds it unset — even when the table
// then refuses, mirroring the Python call order — and attempts increment
// per scheduled wait. wait is nil when the table is closed.
func RateLimitNext(statusCode int, reason string, retryable bool, window float64, deadline *float64, attempts int, resetAfter *float64, now float64) (wait *float64, newDeadline *float64, newAttempts int) {
	newDeadline, newAttempts = deadline, attempts
	if !IsRateLimitRetryClassified(statusCode, reason, retryable) {
		return nil, newDeadline, newAttempts
	}
	if newDeadline == nil {
		d := now + window
		newDeadline = &d
	}
	w, err := RateLimitWait(attempts+1, resetAfter, window, *newDeadline-now)
	if err != nil {
		return nil, newDeadline, newAttempts
	}
	newAttempts = attempts + 1
	return &w, newDeadline, newAttempts
}

// TransportNext mirrors next_transport_retry: unlike the rate-limit table,
// a disabled window (<= 0) refuses BEFORE the deadline is ever stamped, and
// the attempts counter increments before the wait is computed. wait is nil
// when the window is closed.
func TransportNext(reason string, retryable bool, window float64, deadline *float64, attempts int, now float64) (wait *float64, newDeadline *float64, newAttempts int) {
	newDeadline, newAttempts = deadline, attempts
	if !IsTransportRetryClassified(reason, retryable) || window <= 0 {
		return nil, newDeadline, newAttempts
	}
	if newDeadline == nil {
		d := now + window
		newDeadline = &d
	}
	remaining := *newDeadline - now
	if remaining <= 0 {
		return nil, newDeadline, newAttempts
	}
	newAttempts = attempts + 1
	w := math.Min(JitteredBase(newAttempts, TransportBaseDelay, TransportMaxDelay), remaining)
	return &w, newDeadline, newAttempts
}

// RetryWindowSeconds mirrors retry_utils.retry_window_seconds: the
// defensive read of an agent retry-window attribute
// (_rate_limit_retry_window_seconds / _transport_retry_window_seconds).
// Agent-likes may expose the value as a callable or a non-numeric value; a
// func is invoked exactly once (a panic reads as disabled, mirroring the
// Python twin's except-Exception; a callable returning a callable is NOT
// resolved further, mirroring float() raising TypeError on it), and
// anything that does not coerce to a finite float reads as 0.0 — a
// disabled window, which closes the extended-retry table exactly as an
// explicit window=0 does. Negative values pass through: the callers treat
// window <= 0 as disabled either way.
func RetryWindowSeconds(raw any) (window float64) {
	if f, ok := raw.(func() any); ok {
		defer func() {
			if recover() != nil {
				window = 0
			}
		}()
		return coerceWindowValue(f())
	}
	return coerceWindowValue(raw)
}

// NoteRateLimitFailure mirrors note_rate_limit_failure: the retry prolog
// stamps the window deadline from the FIRST rate-limit failure of the
// turn, so earlier regular-retry time counts against the window. A
// disabled window (<= 0) or an already-stamped deadline leaves the
// deadline untouched; otherwise the deadline becomes now + window.
func NoteRateLimitFailure(window float64, deadline *float64, now float64) *float64 {
	if window <= 0 || deadline != nil {
		return deadline
	}
	d := now + window
	return &d
}

// coerceWindowValue is the non-callable coercion core of
// RetryWindowSeconds: numbers pass through (non-finite reads as disabled,
// matching the Python twin's math.isfinite guard), bools follow Python's
// float() coercion (true → 1.0), numeric strings parse, and every other
// shape — including a func value — reads as a disabled window.
func coerceWindowValue(raw any) float64 {
	switch t := raw.(type) {
	case bool:
		if t {
			return 1
		}
		return 0
	case string:
		v, err := strconv.ParseFloat(strings.TrimSpace(t), 64)
		if err != nil {
			return 0
		}
		return finiteOrZero(v)
	case float64:
		return finiteOrZero(t)
	case float32:
		return finiteOrZero(float64(t))
	case int:
		return float64(t)
	case int64:
		return float64(t)
	default:
		return 0
	}
}

// finiteOrZero reads a non-finite coercion (NaN, ±Inf) as a disabled
// window, matching the Python twin's math.isfinite guard.
func finiteOrZero(v float64) float64 {
	if math.IsNaN(v) || math.IsInf(v, 0) {
		return 0
	}
	return v
}

// ExtendedKind mirrors extended_retry_kind: the rate-limit table answers
// first (a 429 is the more specific verdict and its window is the
// week-scale one), the transport window second; "" when neither is open.
func ExtendedKind(rateLimitWait, transportWait *float64) string {
	if rateLimitWait != nil {
		return "rate_limit"
	}
	if transportWait != nil {
		return "transport"
	}
	return ""
}

// epochMillisCutoff mirrors _parse_absolute_timestamp: a numeric timestamp
// past this is epoch milliseconds, not seconds.
const epochMillisCutoff = 1_000_000_000_000

// ParseAbsoluteTimestamp mirrors credential_pool._parse_absolute_timestamp:
// epoch seconds, epoch milliseconds, or an ISO-8601 string (offset-bearing
// or naive — naive reads as local time, matching datetime.timestamp()) into
// epoch seconds. nil for absent/blank/non-positive/unparseable input. The
// Python twin's isinstance(True, int) sneak-through maps a bool to epoch
// 1.0 (1970), which every consumer treats as an expired/absent reset; this
// twin refuses bools outright — the same downstream outcome.
func ParseAbsoluteTimestamp(value any) *float64 {
	switch t := value.(type) {
	case nil:
		return nil
	case bool:
		return nil
	case float64:
		return absoluteNumeric(t)
	case int:
		return absoluteNumeric(float64(t))
	case string:
		raw := strings.TrimSpace(t)
		if raw == "" {
			return nil
		}
		if f, err := strconv.ParseFloat(raw, 64); err == nil {
			return absoluteNumeric(f)
		}
		return parseISO8601(raw)
	default:
		return nil
	}
}

func absoluteNumeric(v float64) *float64 {
	if v <= 0 {
		return nil
	}
	if v > epochMillisCutoff {
		v /= 1000
	}
	return &v
}

// parseISO8601 covers the forms datetime.fromisoformat accepts that
// providers actually send: RFC 3339 with sub-second precision, a space
// separator, and a bare date. "Z" is rewritten to +00:00 first, matching
// the Python twin's pre-replace.
func parseISO8601(raw string) *float64 {
	raw = strings.ReplaceAll(raw, "Z", "+00:00")
	layouts := []string{
		time.RFC3339Nano,
		"2006-01-02T15:04:05",
		"2006-01-02 15:04:05-07:00",
		"2006-01-02 15:04:05",
		"2006-01-02",
	}
	for _, layout := range layouts {
		if when, err := time.ParseInLocation(layout, raw, time.Local); err == nil {
			v := float64(when.Unix())
			return &v
		}
	}
	return nil
}

// ProviderResetSeconds mirrors transport_retry._provider_reset_seconds:
// seconds until the provider's stated reset (reset_at in any
// ParseAbsoluteTimestamp form), or nil when absent, unparseable, or in the
// past — a past reset is never a reason to shorten a wait.
func ProviderResetSeconds(resetAt any, now float64) *float64 {
	reset := ParseAbsoluteTimestamp(resetAt)
	if reset == nil {
		return nil
	}
	remaining := *reset - now
	if remaining <= 0 {
		return nil
	}
	return &remaining
}
