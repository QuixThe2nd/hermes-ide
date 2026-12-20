package retrybackoff

import (
	"bytes"
	"encoding/json"
	"math"
	"os"
	"path/filepath"
	"testing"
	"time"
)

var fixedNow = time.Date(2026, time.November, 24, 12, 0, 0, 0, time.UTC)

type sharedCase map[string]any

func loadSharedCases(t *testing.T) []sharedCase {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join("testdata", "retrybackoff_cases.json"))
	if err != nil {
		t.Fatalf("read shared table: %v", err)
	}
	var doc struct {
		Cases []sharedCase `json:"cases"`
	}
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.UseNumber()
	if err := dec.Decode(&doc); err != nil {
		t.Fatalf("decode shared table: %v", err)
	}
	return doc.Cases
}

func str(v any) string {
	s, _ := v.(string)
	return s
}

func intOf(t *testing.T, v any, def int) int {
	t.Helper()
	n, ok := v.(json.Number)
	if !ok {
		return def
	}
	i, err := n.Int64()
	if err != nil {
		return def
	}
	return int(i)
}

func floatOf(t *testing.T, v any) (float64, bool) {
	t.Helper()
	n, ok := v.(json.Number)
	if !ok {
		return 0, false
	}
	f, err := n.Float64()
	if err != nil {
		return 0, false
	}
	return f, true
}

func boolOf(v any) bool {
	b, _ := v.(bool)
	return b
}

// TestSharedTableMatchesPythonExpectations runs the same
// testdata/retrybackoff_cases.json the Python contract test drives: every
// case's expect was computed by the real Python implementation (datetime
// pinned, the jitter draw patched to its base for the deterministic ops), so
// a failure here means the Go twin drifted from the runtime contract.
func TestSharedTableMatchesPythonExpectations(t *testing.T) {
	for _, c := range loadSharedCases(t) {
		name := str(c["name"])
		t.Run(name, func(t *testing.T) {
			answer := goAnswer(t, c)
			if !jsonEqual(answer, c["expect"]) {
				t.Fatalf("go answer ≠ python expect\n go:   %#v\n want: %#v", answer, c["expect"])
			}
		})
	}
}

func goAnswer(t *testing.T, c sharedCase) any {
	switch op := str(c["op"]); op {
	case "parse_retry_after":
		wait := ParseRetryAfter(normalize(c["raw"]), fixedNow)
		if wait == nil {
			return map[string]any{"wait": nil}
		}
		return map[string]any{"wait": *wait}
	case "jittered_base":
		base, _ := floatOf(t, c["base_delay"])
		max, _ := floatOf(t, c["max_delay"])
		return map[string]any{"base": JitteredBase(intOf(t, c["attempt"], 1), base, max)}
	case "jitter_bounds":
		base, _ := floatOf(t, c["base_delay"])
		max, _ := floatOf(t, c["max_delay"])
		ratio, _ := floatOf(t, c["jitter_ratio"])
		lo, hi := JitterBounds(intOf(t, c["attempt"], 1), base, max, ratio)
		return map[string]any{"lo": lo, "hi": hi}
	case "zai_overload":
		status := 0
		if n, ok := c["status_code"].(json.Number); ok {
			if v, err := n.Int64(); err == nil {
				status = int(v)
			}
		}
		return map[string]any{"overload": ZaiOverload(str(c["base_url"]), str(c["model"]), status, str(c["text"]))}
	case "adaptive_policy":
		wait, policy := AdaptivePolicy(
			intOf(t, c["attempt"], 1), boolOf(c["zai"]), intOf(t, c["short_attempts"], ZaiShortAttempts), numOr(t, c, "default_wait"),
		)
		var policyOut any
		if policy != "" {
			policyOut = policy
		}
		return map[string]any{"wait": wait, "policy": policyOut}
	case "zai_ceiling":
		return map[string]any{"ceiling": ZaiCeiling(intOf(t, c["short_attempts"], ZaiShortAttempts))}
	case "format_reset_window":
		seconds, _ := floatOf(t, c["seconds"])
		return map[string]any{"window": FormatResetWindow(seconds)}
	case "reset_delay_from_message":
		seconds := ResetDelayFromMessage(str(c["message"]))
		if seconds == nil {
			return map[string]any{"seconds": nil}
		}
		return map[string]any{"seconds": *seconds}
	case "surface":
		var ra *float64
		if v, ok := floatOf(t, c["retry_after"]); ok {
			ra = &v
		}
		wait, surface := ComputeWaitSurface(intOf(t, c["retry_count"], 1), ra, boolOf(c["is_rate_limited"]), boolOf(c["zai"]))
		return map[string]any{"wait": wait, "surface": surface}
	case "rate_limit_wait":
		var ra *float64
		if v, ok := floatOf(t, c["reset_after"]); ok {
			ra = &v
		}
		window, ok := floatOf(t, c["window"])
		if !ok {
			window = 604800
		}
		remaining, ok := floatOf(t, c["remaining"])
		if !ok {
			remaining = window
		}
		wait, err := RateLimitWait(intOf(t, c["attempt"], 1), ra, window, remaining)
		if err != nil {
			return map[string]any{"error": err.Error()}
		}
		return map[string]any{"wait": wait}
	case "rate_limit_status":
		wait, _ := floatOf(t, c["wait"])
		return map[string]any{"status": RateLimitStatus(str(c["reset_hint"]), wait)}
	case "rate_limit_classified":
		return map[string]any{"qualifies": IsRateLimitRetryClassified(
			intOf(t, c["status_code"], 0), str(c["reason"]), boolOf(c["retryable"]))}
	case "transport_classified":
		return map[string]any{"qualifies": IsTransportRetryClassified(
			str(c["reason"]), boolOf(c["retryable"]))}
	case "rate_limit_next":
		window, ok := floatOf(t, c["window"])
		if !ok {
			window = DefaultRateLimitRetryWindowSeconds
		}
		wait, deadline, attempts := RateLimitNext(
			intOf(t, c["status_code"], 0), str(c["reason"]), boolOf(c["retryable"]),
			window, floatPtrOf(t, c["deadline"]), intOf(t, c["attempts"], 0),
			floatPtrOf(t, c["reset_after"]), numOr(t, c, "now"),
		)
		return nextAnswer(wait, deadline, attempts)
	case "transport_next":
		window, ok := floatOf(t, c["window"])
		if !ok {
			window = DefaultTransportRetryWindowSeconds
		}
		wait, deadline, attempts := TransportNext(
			str(c["reason"]), boolOf(c["retryable"]),
			window, floatPtrOf(t, c["deadline"]), intOf(t, c["attempts"], 0), numOr(t, c, "now"),
		)
		return nextAnswer(wait, deadline, attempts)
	case "extended_kind":
		return map[string]any{"kind": ExtendedKind(
			floatPtrOf(t, c["rate_limit_wait"]), floatPtrOf(t, c["transport_wait"]))}
	case "provider_reset_seconds":
		return map[string]any{"seconds": ProviderResetSeconds(
			normalize(c["reset_at"]), numOr(t, c, "now"))}
	case "retry_window_seconds":
		return map[string]any{"window": RetryWindowSeconds(normalize(c["raw"]))}
	default:
		t.Fatalf("unknown op %q", op)
		return nil
	}
}

// floatPtrOf reads an optional JSON number as *float64 (nil when absent).
func floatPtrOf(t *testing.T, v any) *float64 {
	t.Helper()
	if f, ok := floatOf(t, v); ok {
		return &f
	}
	return nil
}

// nextAnswer renders the shared (wait, deadline, attempts) answer shape of
// the *_next ops: nil pointers as JSON null.
func nextAnswer(wait, deadline *float64, attempts int) map[string]any {
	return map[string]any{"wait": wait, "deadline": deadline, "attempts": attempts}
}

func numOr(t *testing.T, c sharedCase, k string) float64 {
	t.Helper()
	if v, ok := floatOf(t, c[k]); ok {
		return v
	}
	return 0
}

func jsonEqual(a, b any) bool {
	ab, err := json.Marshal(canonical(a))
	if err != nil {
		return false
	}
	bb, err := json.Marshal(canonical(b))
	if err != nil {
		return false
	}
	return bytes.Equal(ab, bb)
}

func canonical(v any) any {
	switch t := v.(type) {
	case json.Number:
		if f, err := t.Float64(); err == nil {
			return f
		}
		return t.String()
	case float64:
		return t
	case map[string]any:
		for k, item := range t {
			t[k] = canonical(item)
		}
		return t
	case []any:
		for i, item := range t {
			t[i] = canonical(item)
		}
		return t
	default:
		return v
	}
}

// TestQuotaGrammarBeatsExplicitRetryAfter pins the credential-pool
// precedence: a body carrying both describes a short throttle inside a long
// quota window, and the quota grammar is tried first.
func TestQuotaGrammarBeatsExplicitRetryAfter(t *testing.T) {
	v := ResetDelayFromMessage("quotaResetDelay: 200ms; retry after 30s")
	if v == nil || *v != 0.2 {
		t.Fatalf("quotaResetDelay must win, got %v", v)
	}
	v = ResetDelayFromMessage("retry after 30s; usage resets in 4hr")
	if v == nil || *v != 30 {
		t.Fatalf("explicit retry-after must beat resets-in, got %v", v)
	}
}

// TestRetryAfterCapAndZeroClamp pins the consumer's post-processing: 600s
// cap, and a zero/expired cooldown treated as absent.
func TestRetryAfterCapAndZeroClamp(t *testing.T) {
	seven := 700.0
	wait, surface := ComputeWaitSurface(1, &seven, false, false)
	if wait != 600 || surface != SurfaceEmit {
		t.Fatalf("700s Retry-After must cap to 600s and emit, got %v/%v", wait, surface)
	}
	zero := 0.0
	wait, surface = ComputeWaitSurface(2, &zero, false, false)
	if wait != JitteredBase(2, DefaultBaseDelay, DefaultMaxDelay) || surface != SurfaceBuffer {
		t.Fatalf("zero Retry-After must fall back to jittered backoff, got %v/%v", wait, surface)
	}
}

// TestAdaptiveLongSurfacesAndNothingElse pins the surface asymmetry: only
// the long Z.AI policy emits; an adaptive turn with a long Retry-After
// still buffers (the table pins the same, this states it as a law).
func TestAdaptiveLongSurfacesAndNothingElse(t *testing.T) {
	ra := 200.0
	if _, surface := ComputeWaitSurface(1, &ra, true, false); surface != SurfaceBuffer {
		t.Fatal("adaptive with Retry-After must buffer")
	}
	if _, surface := ComputeWaitSurface(4, nil, false, true); surface != SurfaceEmit {
		t.Fatal("long Z.AI policy must emit")
	}
	if _, surface := ComputeWaitSurface(2, nil, false, true); surface != SurfaceBuffer {
		t.Fatal("short Z.AI policy must buffer")
	}
	if _, surface := ComputeWaitSurface(1, nil, false, false); surface != SurfaceBuffer {
		t.Fatal("plain retry must buffer")
	}
}

// TestCeilingCoversTheFullSchedule pins the relationship between the retry
// ceiling and the long schedule: the last long entry is attempt
// ceiling-1, and one past it the loop has already given up.
func TestCeilingCoversTheFullSchedule(t *testing.T) {
	ceiling := ZaiCeiling(ZaiShortAttempts)
	if ceiling != ZaiShortAttempts+len(ZaiLongBackoff)+1 {
		t.Fatalf("ceiling = %d", ceiling)
	}
	wait, _ := AdaptivePolicy(ceiling-1, true, ZaiShortAttempts, 2)
	if wait != ZaiLongBackoff[len(ZaiLongBackoff)-1] {
		t.Fatalf("attempt ceiling-1 must sit on the last long entry, got %v", wait)
	}
}

// TestJitterEnvelopeContainsBase pins that the base is the envelope floor
// and the ratio scales the ceiling (the Python twin draws uniformly inside
// this envelope; the twin states it, the contract test exercises the draw).
func TestJitterEnvelopeContainsBase(t *testing.T) {
	lo, hi := JitterBounds(3, 5, 120, 0.5)
	if lo != 20 || hi != 30 {
		t.Fatalf("envelope = [%v, %v], want [20, 30]", lo, hi)
	}
}

// TestBoolAndGarbageRetryAfterRefuse pins the parser's refusals: bools are
// not numbers, garbage is not an HTTP-date.
func TestBoolAndGarbageRetryAfterRefuse(t *testing.T) {
	if v := ParseRetryAfter(true, fixedNow); v != nil {
		t.Fatalf("bool must parse to nil, got %v", *v)
	}
	if v := ParseRetryAfter("abc", fixedNow); v != nil {
		t.Fatalf("garbage must parse to nil, got %v", *v)
	}
	if v := ParseRetryAfter("Wed, 21 Oct 2015 07:28:00 GMT", fixedNow); v == nil || *v != 0 {
		t.Fatalf("past HTTP-date must clamp to 0, got %v", v)
	}
}

// TestRateLimitWaitResetTimeFirstAndClamped pins the extended-window laws:
// a stated provider reset IS the wait — whether longer OR shorter than the
// doubling schedule, never capped at 600s, floored at the 1s base quantum —
// and no wait exceeds the remaining window.
func TestRateLimitWaitResetTimeFirstAndClamped(t *testing.T) {
	long := 3480.0
	short := 45.0
	subSecond := 0.2
	window := 604800.0
	for attempt := 1; attempt <= 12; attempt++ {
		doubling, err := RateLimitWait(attempt, nil, window, window)
		if err != nil {
			t.Fatalf("attempt %d without reset refused: %v", attempt, err)
		}
		if withLong, err := RateLimitWait(attempt, &long, window, window); err != nil || withLong != long {
			t.Errorf("attempt %d: the stated reset is the wait regardless of the schedule (%v): %v, %v", attempt, doubling, withLong, err)
		}
		if withShort, err := RateLimitWait(attempt, &short, window, window); err != nil || withShort != short {
			t.Errorf("attempt %d: a short stated reset must shorten the wait (%v): %v, %v", attempt, doubling, withShort, err)
		}
		if withSub, err := RateLimitWait(attempt, &subSecond, window, window); err != nil || withSub != RateLimitBaseDelay {
			t.Errorf("attempt %d: a sub-second reset must floor at the base quantum: %v, %v", attempt, withSub, err)
		}
	}
	remaining := 100.0
	got, err := RateLimitWait(6, &long, window, remaining)
	if err != nil {
		t.Fatalf("clamped wait refused: %v", err)
	}
	if got != remaining {
		t.Errorf("wait must clamp to the remaining window: got %v, want %v", got, remaining)
	}
	if _, err := RateLimitWait(1, nil, 0, 0); err != ErrNoResetTable {
		t.Errorf("window 0 must refuse as legacy fast-fail, got %v", err)
	}
	if _, err := RateLimitWait(1, nil, window, 0); err != ErrWindowSpent {
		t.Errorf("spent window must refuse, got %v", err)
	}
}

// TestRateLimitWaitSchedulePinnedUnderFakeClock mirrors
// tests/agent/test_rate_limit_schedule.py: the exact doubling schedule and
// the full 7-day window walk, driven by a simulated clock (now advances by
// exactly each scheduled wait) so no real sleeping is involved. The Python
// pin patches jittered_backoff to its jitter-free core; here JitteredBase
// IS that core, so the pin is exact in both twins.
func TestRateLimitWaitSchedulePinnedUnderFakeClock(t *testing.T) {
	const sevenDays = 7 * 24 * 60 * 60
	if DefaultRateLimitRetryWindowSeconds != sevenDays {
		t.Fatalf("the extended window is a week: got %v, want %v",
			DefaultRateLimitRetryWindowSeconds, float64(sevenDays))
	}
	window := DefaultRateLimitRetryWindowSeconds

	// 1. No reset hint: the schedule doubles 1, 2, 4, … and sits at the
	// 600s per-attempt cap once the doubling crosses it.
	wantSchedule := []float64{1, 2, 4, 8, 16, 32, 64, 128, 256, 512, 600, 600, 600}
	for attempt := 1; attempt <= len(wantSchedule); attempt++ {
		got, err := RateLimitWait(attempt, nil, window, window)
		if err != nil {
			t.Fatalf("attempt %d refused inside a fresh window: %v", attempt, err)
		}
		if got != wantSchedule[attempt-1] {
			t.Errorf("attempt %d: got wait %v, want %v", attempt, got, wantSchedule[attempt-1])
		}
	}

	// 2. The window walk: a fake clock starts at the first rate-limit
	// failure and advances by exactly each scheduled wait, deriving
	// remaining = window − now exactly as the turn loop derives it from
	// the first-failure deadline.
	now := 0.0
	var waits []float64
	var walkErr error
	for attempt := 1; ; attempt++ {
		wait, err := RateLimitWait(attempt, nil, window, window-now)
		if err != nil {
			walkErr = err
			break
		}
		waits = append(waits, wait)
		now += wait
	}
	if walkErr != ErrWindowSpent {
		t.Fatalf("a spent window must refuse with ErrWindowSpent, got %v", walkErr)
	}
	// The walk length is exact: the doubling prefix sums to 1623s
	// (1+2+…+512+600), then 1005 waits at the 600s cap spend 603000s, and
	// the final wait is clamped to the 177s still remaining — 1017 waits in
	// all. Every wait is an integer, so float64 pins all of this exactly.
	if len(waits) != 1017 {
		t.Fatalf("the 7-day window fits exactly 1017 waits: got %d", len(waits))
	}
	doublingPrefix := []float64{1, 2, 4, 8, 16, 32, 64, 128, 256, 512, 600}
	for i, want := range doublingPrefix {
		if waits[i] != want {
			t.Errorf("walk wait %d: got %v, want %v", i+1, waits[i], want)
		}
	}
	for i := len(doublingPrefix); i < len(waits)-1; i++ {
		if waits[i] != RateLimitMaxDelay {
			t.Errorf("walk wait %d: capped stretch must sit at %v, got %v", i+1, RateLimitMaxDelay, waits[i])
		}
	}
	if last := waits[len(waits)-1]; last != 177.0 {
		t.Errorf("the final wait is clamped to exactly the 177s remaining: got %v", last)
	}
	sum := 0.0
	for _, w := range waits {
		sum += w
	}
	if sum != window {
		t.Errorf("the walk spends the whole 7-day window exactly: got %v, want %v", sum, window)
	}

	// 3. A provider reset hint is the wait, unclamped by the 600s schedule
	// cap — but still clamped to the remaining window.
	long := 3600.0
	if got, err := RateLimitWait(12, &long, window, window); err != nil || got != long {
		t.Errorf("a hint past the schedule cap is honoured verbatim: got %v, %v", got, err)
	}
	short := 45.0
	if got, err := RateLimitWait(8, &short, window, window); err != nil || got != short {
		t.Errorf("a short hint shortens the wait below the schedule: got %v, %v", got, err)
	}
	subSecond := 0.2
	if got, err := RateLimitWait(1, &subSecond, window, window); err != nil || got != RateLimitBaseDelay {
		t.Errorf("a sub-second hint floors at the base quantum: got %v, %v", got, err)
	}
	if got, err := RateLimitWait(1, &long, window, 100.0); err != nil || got != 100.0 {
		t.Errorf("a hint still clamps to the remaining window: got %v, %v", got, err)
	}

	// 4. A disabled window refuses as the legacy fast-fail — a reset hint
	// does not reopen it — and a spent window refuses even with a hint.
	for _, disabled := range []float64{0, -1} {
		if _, err := RateLimitWait(1, nil, disabled, disabled); err != ErrNoResetTable {
			t.Errorf("window %v must refuse as no reset table, got %v", disabled, err)
		}
		if _, err := RateLimitWait(1, &long, disabled, disabled); err != ErrNoResetTable {
			t.Errorf("window %v with a hint must still refuse as no reset table, got %v", disabled, err)
		}
	}
	if _, err := RateLimitWait(1, &long, window, 0); err != ErrWindowSpent {
		t.Errorf("a spent window refuses even with a reset hint, got %v", err)
	}

	// 5. A window smaller than one base wait still schedules: the single
	// wait clamps to the whole window, and the next consult finds the
	// window spent.
	tiny := 0.5
	got, err := RateLimitWait(1, nil, tiny, tiny)
	if err != nil {
		t.Fatalf("a sub-quantum window must still schedule: %v", err)
	}
	if got != tiny {
		t.Errorf("the only wait clamps to the whole sub-quantum window: got %v, want %v", got, tiny)
	}
	if _, err := RateLimitWait(2, nil, tiny, tiny-got); err != ErrWindowSpent {
		t.Errorf("after the clamped wait the window is spent, got %v", err)
	}
}

// TestRateLimitNextBookkeeping pins the per-turn state machine: the first
// qualifying consult stamps deadline = now + window (and stamps it even
// when a disabled table then refuses — the Python call order), later
// consults keep it, and attempts increment per scheduled wait only.
func TestRateLimitNextBookkeeping(t *testing.T) {
	wait, deadline, attempts := RateLimitNext(429, ReasonRateLimit, true, 604800, nil, 0, nil, 1000)
	if wait == nil || *wait != RateLimitBaseDelay {
		t.Fatalf("first consult must schedule the base-quantum wait, got %v", wait)
	}
	if deadline == nil || *deadline != 1000+604800 {
		t.Fatalf("first consult must stamp deadline = now + window, got %v", deadline)
	}
	if attempts != 1 {
		t.Fatalf("a scheduled wait must increment attempts, got %d", attempts)
	}
	// A non-429 verdict leaves every field untouched.
	wait, deadline, attempts = RateLimitNext(401, "auth", false, 604800, deadline, attempts, nil, 1000)
	if wait != nil || deadline == nil || *deadline != 1000+604800 || attempts != 1 {
		t.Fatalf("a non-qualifying verdict must not touch the bookkeeping: %v %v %d", wait, deadline, attempts)
	}
	// A disabled window refuses but the consult still stamps the deadline
	// (bug-compatible with next_rate_limit_retry's call order).
	wait, deadline, attempts = RateLimitNext(429, ReasonRateLimit, true, 0, nil, 0, nil, 1000)
	if wait != nil || deadline == nil || *deadline != 1000 {
		t.Fatalf("disabled window: wait nil, deadline stamped at now+window: %v %v", wait, deadline)
	}
	if attempts != 0 {
		t.Fatalf("a refused consult must not increment attempts, got %d", attempts)
	}
	// Window spent: past deadline refuses without moving attempts.
	past := 999.0
	wait, _, attempts = RateLimitNext(429, ReasonRateLimit, true, 604800, &past, 3, nil, 1000)
	if wait != nil || attempts != 3 {
		t.Fatalf("a spent window must refuse in place: %v %d", wait, attempts)
	}
}

// TestTransportNextBookkeeping pins the transport window's asymmetries: a
// disabled window refuses BEFORE any deadline is stamped, and the wait is
// the capped backoff clamped to the remaining window.
func TestTransportNextBookkeeping(t *testing.T) {
	wait, deadline, _ := TransportNext(ReasonTimeout, true, 0, nil, 0, 1000)
	if wait != nil || deadline != nil {
		t.Fatalf("a disabled transport window must refuse without stamping: %v %v", wait, deadline)
	}
	wait, deadline, attempts := TransportNext(ReasonTimeout, true, 1500, nil, 0, 1000)
	if wait == nil || *wait != TransportBaseDelay {
		t.Fatalf("first transport consult must schedule the base wait, got %v", wait)
	}
	if deadline == nil || *deadline != 2500 || attempts != 1 {
		t.Fatalf("bookkeeping = %v/%d, want deadline 2500, attempts 1", deadline, attempts)
	}
	// 1s from the deadline the scheduled wait clamps to what is left.
	wait, _, _ = TransportNext(ReasonTimeout, true, 1500, deadline, attempts, 2499)
	if wait == nil || *wait != 1 {
		t.Fatalf("the wait must clamp to the remaining window, got %v", wait)
	}
	if wait, _, _ := TransportNext(ReasonRateLimit, true, 1500, nil, 0, 1000); wait != nil {
		t.Fatalf("rate-limit verdicts belong to the other table, got %v", wait)
	}
}

// TestNextRetriesTolerateNonNumericWindow mirrors the Python twin's
// scheduler tolerance (tests/agent/test_retry_window_read.py): an agent
// whose window attribute does not coerce — a bound method, a non-numeric
// value, a panicking accessor — reads as a disabled window, and both
// extended-retry tables answer exactly as they do for an explicit
// window=0 instead of raising. The Go twin's window arrives as a plain
// float64, so this pins the composition: RetryWindowSeconds feeds
// RateLimitNext / TransportNext, and a coerced 0.0 closes both tables
// with the same bookkeeping the numeric rows above pin.
func TestNextRetriesTolerateNonNumericWindow(t *testing.T) {
	unreadable := []any{
		"soon",
		nil,
		func() any { return nil },
		func() any { return "soon" },
		func() any { panic("nope") },
	}
	for _, raw := range unreadable {
		window := RetryWindowSeconds(raw)
		if window != 0 {
			t.Fatalf("%v must read as a disabled window, got %v", raw, window)
		}
		// The rate-limit table stamps the deadline defensively before the
		// scheduler refuses (the Python twin does the same on the agent);
		// the wait is nil and no attempt is consumed.
		wait, deadline, attempts := RateLimitNext(429, ReasonRateLimit, true, window, nil, 0, nil, 1000)
		if wait != nil || attempts != 0 {
			t.Fatalf("a disabled rate-limit window must close the table, got wait=%v attempts=%d", wait, attempts)
		}
		if deadline == nil || *deadline != 1000 {
			t.Fatalf("the rate-limit deadline is stamped defensively as now+window, got %v", deadline)
		}
		// The transport table refuses BEFORE stamping anything.
		wait, deadline, attempts = TransportNext(ReasonTimeout, true, window, nil, 0, 1000)
		if wait != nil || deadline != nil || attempts != 0 {
			t.Fatalf("a disabled transport window must refuse without stamping: %v %v %d", wait, deadline, attempts)
		}
	}
	// A callable carrying a real number keeps the table open: the first
	// consult schedules the base wait and stamps the full window.
	window := RetryWindowSeconds(func() any { return 120.0 })
	if window != 120 {
		t.Fatalf("a numeric callable must be invoked, got %v", window)
	}
	wait, deadline, attempts := RateLimitNext(429, ReasonRateLimit, true, window, nil, 0, nil, 1000)
	if wait == nil || *wait != RateLimitBaseDelay {
		t.Fatalf("a coerced window must schedule the base wait, got %v", wait)
	}
	if deadline == nil || *deadline != 1120 || attempts != 1 {
		t.Fatalf("bookkeeping = %v/%d, want deadline 1120, attempts 1", deadline, attempts)
	}
}

// TestNoteRateLimitFailureStampsOnce mirrors the Python twin's
// first-failure stamping (test_transport_retry_budget.py): the deadline is
// set from the first failure and later failures must not move it; a
// disabled window never stamps.
func TestNoteRateLimitFailureStampsOnce(t *testing.T) {
	deadline := NoteRateLimitFailure(100, nil, 1000)
	if deadline == nil || *deadline != 1100 {
		t.Fatalf("first failure must stamp now+window, got %v", deadline)
	}
	if again := NoteRateLimitFailure(100, deadline, 1050); again != deadline {
		t.Fatalf("a stamped deadline must not move, got %v", again)
	}
	for _, disabled := range []float64{0, -1} {
		if d := NoteRateLimitFailure(disabled, nil, 1000); d != nil {
			t.Fatalf("a disabled window must never stamp, got %v", d)
		}
	}
	// An unreadable window coerces to disabled and never stamps.
	if d := NoteRateLimitFailure(RetryWindowSeconds("soon"), nil, 1000); d != nil {
		t.Fatalf("a coerced-disabled window must never stamp, got %v", d)
	}
}

// TestExtendedKindPrecedence pins the table order: rate-limit first,
// transport second, "" when both are closed.
func TestExtendedKindPrecedence(t *testing.T) {
	w := 5.0
	if kind := ExtendedKind(&w, &w); kind != "rate_limit" {
		t.Fatalf("both tables open must answer rate_limit, got %q", kind)
	}
	if kind := ExtendedKind(nil, &w); kind != "transport" {
		t.Fatalf("only transport open must answer transport, got %q", kind)
	}
	if kind := ExtendedKind(nil, nil); kind != "" {
		t.Fatalf("both closed must answer \"\", got %q", kind)
	}
}

// TestParseAbsoluteTimestampForms pins the accepted reset_at shapes: epoch
// seconds, epoch milliseconds, offset-bearing ISO-8601; refusals for
// blank, garbage, non-positive, and bool input.
func TestParseAbsoluteTimestampForms(t *testing.T) {
	if v := ParseAbsoluteTimestamp(1_700_000_000.0); v == nil || *v != 1_700_000_000 {
		t.Fatalf("epoch seconds must pass through, got %v", v)
	}
	if v := ParseAbsoluteTimestamp(1_700_000_000_000.0); v == nil || *v != 1_700_000_000 {
		t.Fatalf("epoch milliseconds must scale down, got %v", v)
	}
	if v := ParseAbsoluteTimestamp("2026-12-20T10:00:00Z"); v == nil || *v != float64(time.Date(2026, 12, 20, 10, 0, 0, 0, time.UTC).Unix()) {
		t.Fatalf("ISO-8601 Z must parse, got %v", v)
	}
	for _, bad := range []any{"", "  ", "not-a-time", 0.0, -5.0, true, nil} {
		if v := ParseAbsoluteTimestamp(bad); v != nil {
			t.Fatalf("%v must refuse, got %v", bad, *v)
		}
	}
}

// TestRetryWindowSecondsCoercionMatrix pins every value shape the
// defensive read accepts or refuses, one row per shape. The shared JSON
// table covers the JSON-expressible rows (both twins answer those
// identically); this matrix additionally pins the shapes JSON cannot
// express — callables, panicking callables, NaN/±Inf, and non-scalar
// types — plus the exact Python-twin semantics for each: a callable is
// invoked exactly once, a callable returning a callable is NOT resolved
// further (the twin's float() raises TypeError on it), and bools follow
// Python's float() coercion.
func TestRetryWindowSecondsCoercionMatrix(t *testing.T) {
	cases := []struct {
		name string
		raw  any
		want float64
	}{
		{"nil is disabled", nil, 0},
		{"float64 passes through", 60.0, 60.0},
		{"float32 coerces", float32(45.5), 45.5},
		{"int coerces", 3600, 3600},
		{"int64 coerces", int64(604800), 604800},
		{"zero is disabled", 0.0, 0},
		{"negative passes through", -5.0, -5.0},
		{"numeric string coerces", "120", 120},
		{"padded numeric string coerces", " 90.5 ", 90.5},
		{"empty string is disabled", "", 0},
		{"blank string is disabled", "   ", 0},
		{"garbage string is disabled", "soon", 0},
		{"bool true is one", true, 1},
		{"bool false is disabled", false, 0},
		{"NaN is disabled", math.NaN(), 0},
		{"positive Inf is disabled", math.Inf(1), 0},
		{"negative Inf is disabled", math.Inf(-1), 0},
		{"map is disabled", map[string]any{"seconds": 60.0}, 0},
		{"slice is disabled", []float64{60.0}, 0},
		{"struct is disabled", struct{ Seconds float64 }{60.0}, 0},
		{"callable returning a number is invoked", func() any { return 45.0 }, 45.0},
		{"callable returning a numeric string coerces", func() any { return "30" }, 30},
		{"callable returning nil is disabled", func() any { return nil }, 0},
		{"callable returning garbage is disabled", func() any { return "soon" }, 0},
		{"panicking callable is disabled", func() any { panic("nope") }, 0},
		{"callable returning a callable is disabled", func() any {
			return func() any { return 12.0 }
		}, 0},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			if got := RetryWindowSeconds(c.raw); got != c.want {
				t.Fatalf("RetryWindowSeconds = %v, want %v", got, c.want)
			}
		})
	}
}

// TestProviderResetSecondsPastIsAbsent pins that a reset at or before now
// never shortens a wait — it reads as no reset at all.
func TestProviderResetSecondsPastIsAbsent(t *testing.T) {
	if v := ProviderResetSeconds(1_700_000_000.0, 1_700_000_100.0); v != nil {
		t.Fatalf("a past reset must be absent, got %v", *v)
	}
	if v := ProviderResetSeconds(1_700_000_100.0, 1_700_000_000.0); v == nil || *v != 100 {
		t.Fatalf("a future reset must answer the delta, got %v", v)
	}
}

// TestFormatDurationCompactTwin pins the twin of
// usage_pricing.format_duration_compact, including the shared %.0f
// ties-to-even rounding.
func TestFormatDurationCompactTwin(t *testing.T) {
	for _, tc := range []struct {
		seconds float64
		want    string
	}{
		{45, "45s"},
		{57.98, "58s"},
		{59.5, "60s"},
		{90, "2m"},
		{3479.9, "58m"},
		{3660, "1h 1m"},
		{3600, "1h"},
		{129600, "1.5d"},
	} {
		if got := FormatDurationCompact(tc.seconds); got != tc.want {
			t.Errorf("FormatDurationCompact(%v) = %q, want %q", tc.seconds, got, tc.want)
		}
	}
}

// normalize converts decoded JSON numbers (json.Number under UseNumber) to
// float64 so the twin's plain-Go signatures see them.
func normalize(v any) any {
	switch t := v.(type) {
	case json.Number:
		if f, err := t.Float64(); err == nil {
			return f
		}
		return t.String()
	case map[string]any:
		for k, item := range t {
			t[k] = normalize(item)
		}
		return t
	default:
		return v
	}
}
