package modelaccounts

import (
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"math/big"
	"regexp"
	"strconv"
	"strings"
	"time"
)

// KimiRequest is Kimi's usage reply, straight from Kimi or as the LiteLLM
// quota endpoint relays it, and the epoch second to count down from. Body is
// the raw text, so the numbers in it reach the comparison unrounded.
type KimiRequest struct {
	Body string  `json:"body"`
	Now  float64 `json:"now"`
}

// KimiQuota is an account's reading. Both values describe the same limit.
type KimiQuota struct {
	Remaining    int     `json:"remaining"`
	ResetSeconds float64 `json:"reset_seconds"`
}

// Quota reads the limit with the least left among `usage` and the entries of
// `usages`, because Kimi refuses requests as soon as any one of them is spent.
//
// An unreadable `usage` fails the reading, since it may be the tightest limit.
// An unreadable entry of `usages` is skipped: Kimi adds and drops entries, and
// one of a new shape must not cost the others.
func (r KimiRequest) Quota() (KimiQuota, error) {
	var payload map[string]json.RawMessage
	if err := json.Unmarshal(nullNonFinite(r.Body), &payload); err != nil || payload == nil {
		return KimiQuota{}, errors.New("kimi: invalid usage payload JSON")
	}
	if emptyJSON.Match(payload["usage"]) {
		return KimiQuota{}, fmt.Errorf("no usage object in kimi payload: %s", firstRunes(r.Body, 200))
	}
	var usage map[string]json.RawMessage
	if err := json.Unmarshal(payload["usage"], &usage); err != nil {
		return KimiQuota{}, errors.New("kimi: invalid usage object in payload")
	}
	tightest, err := kimiUsage(usage)
	if err != nil {
		return KimiQuota{}, err
	}

	// A `usages` that is not an object holds no entries.
	var usages map[string]json.RawMessage
	_ = json.Unmarshal(payload["usages"], &usages)
	for _, raw := range usages {
		if entry, ok := kimiUsagesEntry(raw); ok && entry.tighterThan(tightest) {
			tightest = entry
		}
	}
	return KimiQuota{Remaining: tightest.shown, ResetSeconds: secondsUntil(tightest.reset, r.Now)}, nil
}

// kimiLimit is one of the account's limits. left is the exact percentage left,
// within 0-100, and the only value compared: two limits that round to the same
// whole percentage are not equally spent. shown is that whole percentage.
type kimiLimit struct {
	left  *big.Rat
	shown int
	reset time.Time
}

// tighterThan orders limits by what is left. Of two equally spent limits the
// one resetting later holds the account back for longer.
func (l kimiLimit) tighterThan(other kimiLimit) bool {
	if order := l.left.Cmp(other.left); order != 0 {
		return order < 0
	}
	return l.reset.After(other.reset)
}

// kimiUsage reads the `usage` object, which states either a ready-made
// `remaining` percentage or `limit` and `used`.
func kimiUsage(usage map[string]json.RawMessage) (kimiLimit, error) {
	var limit kimiLimit
	if raw, stated := usage["remaining"]; stated {
		remaining, ok := usageNumber(raw)
		// A string has to be a whole number; a JSON number is truncated.
		fraction := raw[0] == '"' && strings.ContainsAny(string(raw), ".eE")
		if !ok || fraction || math.Abs(remaining.float) > math.MaxInt32 {
			return kimiLimit{}, errors.New("kimi: invalid remaining in usage payload")
		}
		limit.left, limit.shown = remaining.exact, int(remaining.float)
	} else {
		total, totalOK := usageNumber(usage["limit"])
		used, usedOK := usageNumber(usage["used"])
		if !totalOK || !usedOK || total.float <= 0 {
			return kimiLimit{}, errors.New("kimi: invalid limit/used in usage payload")
		}
		limit.left = new(big.Rat).Sub(total.exact, used.exact)
		limit.left.Quo(limit.left, total.exact).Mul(limit.left, hundred)
		// Rounded from floats, as this row always has been: exact arithmetic
		// would show 58 instead of 57 for 425 used out of 1000.
		shown := math.RoundToEven((total.float - used.float) / total.float * 100)
		limit.shown = int(min(100, max(0, shown)))
	}
	limit.left = clampPercent(limit.left)

	reset, ok := kimiTime(usage["resetTime"])
	if !ok {
		return kimiLimit{}, errors.New("kimi: invalid resetTime in usage payload")
	}
	limit.reset = reset
	return limit, nil
}

// kimiUsagesEntry reads one entry of `usages`: the share used, from 0 to 1.
func kimiUsagesEntry(raw json.RawMessage) (kimiLimit, bool) {
	var entry map[string]json.RawMessage
	if err := json.Unmarshal(raw, &entry); err != nil {
		return kimiLimit{}, false
	}
	used, usedOK := kimiNumber(entry["used_ratio"])
	reset, resetOK := kimiTime(entry["reset_time"])
	if !usedOK || !resetOK {
		return kimiLimit{}, false
	}
	left := new(big.Rat).Mul(used.exact, hundred)
	left = clampPercent(left.Sub(hundred, left))
	percent, _ := left.Float64()
	return kimiLimit{left: left, shown: int(math.RoundToEven(percent)), reset: reset}, true
}

var hundred = big.NewRat(100, 1)

func clampPercent(percent *big.Rat) *big.Rat {
	if percent.Sign() < 0 {
		return new(big.Rat)
	}
	if percent.Cmp(hundred) > 0 {
		return hundred
	}
	return percent
}

// number is a decimal both exactly as written and as the nearest float.
type number struct {
	exact *big.Rat
	float float64
}

// decimal excludes what ParseFloat takes beyond plain decimals: "NaN", "Inf"
// and hexadecimal.
var decimal = regexp.MustCompile(`^[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?$`)

// kimiNumber reads a finite JSON number, or a string holding one: Kimi sends
// both.
func kimiNumber(raw json.RawMessage) (number, bool) {
	text := string(raw)
	var quoted string
	if json.Unmarshal(raw, &quoted) == nil {
		text = strings.TrimSpace(quoted)
	}
	if !decimal.MatchString(text) {
		return number{}, false
	}
	float, err := strconv.ParseFloat(text, 64)
	if err != nil { // out of range
		return number{}, false
	}
	if float == 0 { // also a tiny exponent, which Rat refuses to expand
		return number{exact: new(big.Rat)}, true
	}
	exact, ok := new(big.Rat).SetString(text)
	return number{exact: exact, float: float}, ok
}

// usageNumber also takes a boolean for 1 or 0, as `usage` always has been read.
func usageNumber(raw json.RawMessage) (number, bool) {
	switch string(raw) {
	case "true":
		raw = json.RawMessage("1")
	case "false":
		raw = json.RawMessage("0")
	}
	return kimiNumber(raw)
}

// kimiTime reads an ISO 8601 time that states its offset.
func kimiTime(raw json.RawMessage) (time.Time, bool) {
	var text string
	if err := json.Unmarshal(raw, &text); err != nil {
		return time.Time{}, false
	}
	text = strings.Replace(text, " ", "T", 1)
	for _, layout := range []string{time.RFC3339, "2006-01-02T15:04:05Z0700"} {
		if at, err := time.Parse(layout, text); err == nil {
			return at, true
		}
	}
	return time.Time{}, false
}

// secondsUntil counts whole microseconds, and never below zero.
func secondsUntil(reset time.Time, now float64) float64 {
	whole, fraction := math.Modf(now)
	nowMicros := int64(whole)*1e6 + int64(math.RoundToEven(fraction*1e6))
	return float64(max(0, reset.UnixMicro()-nowMicros)) / 1e6
}

// emptyJSON matches an absent value and every empty one.
var emptyJSON = regexp.MustCompile(`^(null|false|""|-?0(\.0+)?([eE][+-]?\d+)?|\[\s*\]|\{\s*\})?$`)

// nonFinite finds the literals JSON does not have but some encoders write, and
// strings, so that their contents are left alone.
var nonFinite = regexp.MustCompile(`"(?:[^"\\]|\\.)*"|-?Infinity|NaN`)

// nullNonFinite makes those literals null, which no field accepts, so that one
// of them costs its own limit and not the whole reply.
func nullNonFinite(body string) []byte {
	return nonFinite.ReplaceAllFunc([]byte(body), func(match []byte) []byte {
		if match[0] == '"' {
			return match
		}
		return []byte("null")
	})
}

func firstRunes(text string, count int) string {
	if runes := []rune(text); len(runes) > count {
		return string(runes[:count])
	}
	return text
}
