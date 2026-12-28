package modelaccounts

import (
	"strings"
	"testing"
	"time"
)

// spentMonth is a live reply from while Kimi refused every request.
const spentMonth = `{"usage":{"limit":"100","remaining":"100","resetTime":"2027-01-02T05:31:14.278904Z"},"limits":[{"window":{"duration":300,"timeUnit":"TIME_UNIT_MINUTE"},"detail":{"limit":"100","remaining":"100","resetTime":"2026-12-27T16:31:14.278904Z"}}],"usages":{"limit_5h":{"used_ratio":0,"reset_time":"2026-12-27T16:31:14Z"},"limit_month_total":{"used_ratio":1,"reset_time":"2027-01-09T00:00:00Z"},"limit_month_code":{"used_ratio":0.8029,"reset_time":"2027-01-09T00:00:00Z"}}}`

// kimiNow is the clock of every case; days are counted from it.
var kimiNow = time.Date(2026, 12, 27, 0, 0, 0, 0, time.UTC)

func readKimi(body string) (KimiQuota, error) {
	return KimiRequest{Body: body, Now: float64(kimiNow.Unix())}.Quota()
}

func wantKimi(t *testing.T, body string, remaining int, resetSeconds float64) {
	t.Helper()
	got, err := readKimi(body)
	if err != nil {
		t.Fatalf("%s: %v", body, err)
	}
	if want := (KimiQuota{Remaining: remaining, ResetSeconds: resetSeconds}); got != want {
		t.Fatalf("%s: reading = %+v, want %+v", body, got, want)
	}
}

func TestKimiSpentMonth(t *testing.T) {
	wantKimi(t, spentMonth, 0, 13*daySeconds)
}

// The reading is the limit with the least left, compared before rounding; its
// percentage and its reset always come from the same limit. `usage` resets in
// 6 days in every case.
func TestKimiTightestLimit(t *testing.T) {
	const day3, day6, day9 = "2026-12-30T00:00:00Z", "2027-01-02T00:00:00Z", "2027-01-05T00:00:00Z"
	entry := func(ratio, reset string) string {
		return `{"used_ratio": ` + ratio + `, "reset_time": "` + reset + `"}`
	}
	cases := []struct {
		name      string
		used      string
		usages    string
		remaining int
		days      float64
	}{
		{"month tighter", "10", `{"a": ` + entry("0.8029", day9) + `}`, 20, 9},
		{"week tighter than month", "10", `{"a": ` + entry("0.5", day9) + `, "b": ` + entry("0.9", day3) + `}`, 10, 3},
		{"usage tighter", "95", `{"a": ` + entry("0.8", day9) + `}`, 5, 6},

		// Each pair shows the same whole percentage; the tighter one resets first.
		{"0.996 loses to spent", "10", `{"a": ` + entry("0.996", day9) + `, "b": ` + entry("1.0", day3) + `}`, 0, 3},
		{"0.996 loses to spent usage", "100", `{"a": ` + entry("0.996", day9) + `}`, 0, 6},
		{"0.7001 beats 0.7", "10", `{"a": ` + entry("0.7", day9) + `, "b": ` + entry("0.7001", day3) + `}`, 30, 3},
		{"beyond float precision", "10", `{"a": ` + entry("0.7", day9) + `, "b": ` + entry("0.70000000000000000001", day3) + `}`, 30, 3},
		{"fractional usage", "89.6", `{"a": ` + entry("0.895", day9) + `}`, 10, 6},

		{"tie, usages resets later", "60", `{"a": ` + entry("0.6", day9) + `}`, 40, 9},
		{"tie, usage resets later", "60", `{"a": ` + entry("0.6", day3) + `}`, 40, 6},
		{"tie within usages", "10", `{"a": ` + entry("0.6", day3) + `, "b": ` + entry("0.6", day9) + `, "c": ` + entry("0.6", day6) + `}`, 40, 9},
		// 100*(1-0.9) is 9.999999999999998 in floats, which would beat `usage`.
		{"tie only exact arithmetic sees", "90", `{"a": ` + entry("0.9", day3) + `}`, 10, 6},

		{"above 1 is spent", "100", `{"a": ` + entry("1.7", day9) + `}`, 0, 9},
		{"above 1 is no tighter than spent", "100", `{"a": ` + entry("1.7", day3) + `}`, 0, 6},
		{"below 0 is untouched", "0", `{"a": ` + entry("-0.5", day9) + `}`, 100, 9},
		{"numeric string", "10", `{"a": ` + entry(`" 0.75 "`, day9) + `}`, 25, 9},
		{"exponent", "10", `{"a": ` + entry("75e-2", day9) + `}`, 25, 9},
		{"vanishing exponent", "0", `{"a": ` + entry("1e-99999999", day9) + `}`, 100, 9},
		{"half rounds to even", "10", `{"a": ` + entry("0.875", day9) + `}`, 12, 9},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			body := `{"usage": {"limit": "100", "used": "` + tc.used + `", "resetTime": "` + day6 + `"}, "usages": ` + tc.usages + `}`
			for range 20 { // the entries are visited in random order
				wantKimi(t, body, tc.remaining, tc.days*daySeconds)
			}
		})
	}
}

// An unreadable entry is skipped: neither `usage` nor the entry beside it is
// lost, whichever of them is the reading.
func TestKimiMalformedUsagesEntries(t *testing.T) {
	const reset = `"reset_time": "2027-01-05T00:00:00Z"`
	for name, entry := range map[string]string{
		"null":              `null`,
		"string":            `"spent"`,
		"list":              `[1]`,
		"empty":             `{}`,
		"no ratio":          `{` + reset + `}`,
		"null ratio":        `{"used_ratio": null, ` + reset + `}`,
		"boolean ratio":     `{"used_ratio": true, ` + reset + `}`,
		"text ratio":        `{"used_ratio": "spent", ` + reset + `}`,
		"empty ratio":       `{"used_ratio": "", ` + reset + `}`,
		"object ratio":      `{"used_ratio": {"value": 1}, ` + reset + `}`,
		"hex ratio":         `{"used_ratio": "0x1p0", ` + reset + `}`,
		"NaN ratio":         `{"used_ratio": NaN, ` + reset + `}`,
		"Infinity ratio":    `{"used_ratio": Infinity, ` + reset + `}`,
		"-Infinity ratio":   `{"used_ratio": -Infinity, ` + reset + `}`,
		"NaN string":        `{"used_ratio": "NaN", ` + reset + `}`,
		"Infinity string":   `{"used_ratio": "Infinity", ` + reset + `}`,
		"overflowing ratio": `{"used_ratio": 1e999, ` + reset + `}`,
		"no reset":          `{"used_ratio": 1}`,
		"null reset":        `{"used_ratio": 1, "reset_time": null}`,
		"numeric reset":     `{"used_ratio": 1, "reset_time": 1799107200}`,
		"bad reset":         `{"used_ratio": 1, "reset_time": "soon"}`,
		"zoneless reset":    `{"used_ratio": 1, "reset_time": "2027-01-05T00:00:00"}`,
	} {
		t.Run(name, func(t *testing.T) {
			usage := `{"usage": {"remaining": 40, "resetTime": "2027-01-02T00:00:00Z"}, "usages": {"NaN \"}": ` + entry
			wantKimi(t, usage+`}}`, 40, 6*daySeconds)
			wantKimi(t, usage+`, "month": {"used_ratio": 0.7, `+reset+`}}}`, 30, 9*daySeconds)
		})
	}
}

// Without readable `usages` the reading is `usage` in any of the forms Kimi has
// sent it.
func TestKimiUsageAlone(t *testing.T) {
	cases := []struct {
		name, usage string
		remaining   int
	}{
		{"remaining string", `"remaining": "42"`, 42},
		{"remaining padded string", `"remaining": " 42 "`, 42},
		{"remaining number", `"remaining": 42`, 42},
		{"remaining number is truncated", `"remaining": 42.7`, 42},
		{"remaining is not clamped", `"remaining": 150`, 150},
		{"remaining boolean", `"remaining": true`, 1},
		{"remaining wins", `"remaining": "42", "limit": "100", "used": "100"`, 42},
		{"strings, fully used", `"limit": "100", "used": "100"`, 0},
		{"strings, one left", `"limit": "100", "used": "99"`, 1},
		{"numbers", `"limit": 200, "used": 50`, 75},
		{"mixed", `"limit": "200", "used": 50`, 75},
		{"rounded", `"limit": 3, "used": 1`, 67},
		{"rounded from floats", `"limit": 1000, "used": 425`, 57},
		{"thousand", `"limit": 1000, "used": 230`, 77},
		{"over the limit", `"limit": "100", "used": "150"`, 0},
		{"far over the limit", `"limit": "100", "used": "250"`, 0},
		{"negative use", `"limit": 100, "used": -20`, 100},
		{"unused", `"limit": 100, "used": 0`, 100},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			body := `{"usage": {` + tc.usage + `, "resetTime": "2026-12-28T01:00:00Z"}`
			for _, rest := range []string{`}`, `, "usages": {}}`, `, "usages": null}`, `, "usages": [1]}`, `, "usages": "x"}`} {
				wantKimi(t, body+rest, tc.remaining, 25*hourSeconds)
			}
		})
	}
}

func TestKimiResetTime(t *testing.T) {
	for reset, seconds := range map[string]float64{
		"2026-12-27T01:00:00Z":             hourSeconds,
		"2026-12-27T01:00:00+00:00":        hourSeconds,
		"2026-12-27 01:00:00+00:00":        hourSeconds,
		"2026-12-27T01:00:00+0000":         hourSeconds,
		"2026-12-27T09:00:00+08:00":        hourSeconds,
		"2026-12-27T00:00:01.278904Z":      1.278904,
		"2026-12-26T23:00:00Z":             0,
		"2026-12-27T00:00:00.123456789Z":   0.123456,
		"2026-12-26T19:00:00.500000-05:00": 0.5,
	} {
		wantKimi(t, `{"usage": {"remaining": 1, "resetTime": "`+reset+`"}}`, 1, seconds)
	}
	quota, err := KimiRequest{Body: `{"usage": {"remaining": 1, "resetTime": "2026-12-27T00:00:01Z"}}`, Now: float64(kimiNow.Unix()) + 0.25}.Quota()
	if err != nil || quota.ResetSeconds != 0.75 {
		t.Fatalf("from a fractional clock: %+v, %v, want 0.75s", quota, err)
	}
}

// An unreadable `usage` is an error even beside a readable `usages`: the limit
// that cannot be read may be the tightest one.
func TestKimiInvalidUsage(t *testing.T) {
	const (
		badJSON      = "kimi: invalid usage payload JSON"
		noUsage      = "no usage object in kimi payload: "
		badUsage     = "kimi: invalid usage object in payload"
		badRemaining = "kimi: invalid remaining in usage payload"
		badLimit     = "kimi: invalid limit/used in usage payload"
		badReset     = "kimi: invalid resetTime in usage payload"
		reset        = `, "resetTime": "2027-01-02T00:00:00Z"`
		usages       = `, "usages": {"month": {"used_ratio": 0.5, "reset_time": "2027-01-05T00:00:00Z"}}`
	)
	cases := []struct{ name, body, want string }{
		{"not JSON", `not-json`, badJSON},
		{"empty reply", ``, badJSON},
		{"list", `[]`, badJSON},
		{"null", `null`, badJSON},
		{"empty object", `{}`, noUsage + `{}`},
		{"other key case", `{"Usage": {"remaining": 1` + reset + `}}`, noUsage},
		{"null usage", `{"usage": null` + usages + `}`, noUsage},
		{"empty usage", `{"usage": { }` + usages + `}`, noUsage},
		{"empty list usage", `{"usage": []}`, noUsage},
		{"empty string usage", `{"usage": ""}`, noUsage},
		{"zero usage", `{"usage": 0.0}`, noUsage},
		{"false usage", `{"usage": false}`, noUsage},
		{"string usage", `{"usage": "x"` + usages + `}`, badUsage},
		{"list usage", `{"usage": [1]}`, badUsage},
		{"number usage", `{"usage": 7}`, badUsage},

		{"text remaining", `{"usage": {"remaining": "abc"` + reset + `}` + usages + `}`, badRemaining},
		{"null remaining", `{"usage": {"remaining": null, "limit": 100, "used": 1` + reset + `}}`, badRemaining},
		{"fractional string remaining", `{"usage": {"remaining": "42.7"` + reset + `}}`, badRemaining},
		{"NaN remaining", `{"usage": {"remaining": NaN` + reset + `}}`, badRemaining},
		{"absurd remaining", `{"usage": {"remaining": 1e30` + reset + `}}`, badRemaining},

		{"missing limit", `{"usage": {"used": "10"` + reset + `}` + usages + `}`, badLimit},
		{"missing used", `{"usage": {"limit": "100"` + reset + `}}`, badLimit},
		{"text limit", `{"usage": {"limit": "abc", "used": "1"` + reset + `}}`, badLimit},
		{"text used", `{"usage": {"limit": "100", "used": "abc"` + reset + `}}`, badLimit},
		{"NaN string limit", `{"usage": {"limit": "NaN", "used": "1"` + reset + `}}`, badLimit},
		{"Infinity string used", `{"usage": {"limit": "100", "used": "Infinity"` + reset + `}}`, badLimit},
		{"NaN limit", `{"usage": {"limit": NaN, "used": 1` + reset + `}}`, badLimit},
		{"Infinity limit", `{"usage": {"limit": Infinity, "used": 1` + reset + `}}`, badLimit},
		{"zero string limit", `{"usage": {"limit": "0", "used": "1"` + reset + `}}`, badLimit},
		{"zero limit", `{"usage": {"limit": 0, "used": 1` + reset + `}}`, badLimit},
		{"negative limit", `{"usage": {"limit": -100, "used": 1` + reset + `}}`, badLimit},
		{"negative string limit", `{"usage": {"limit": "-100", "used": "1"` + reset + `}}`, badLimit},

		{"missing reset", `{"usage": {"remaining": 50}` + usages + `}`, badReset},
		{"numeric reset", `{"usage": {"remaining": 50, "resetTime": 1799107200}}`, badReset},
		{"text reset", `{"usage": {"remaining": 1, "resetTime": "not-a-date"}}`, badReset},
		{"zoneless reset", `{"usage": {"remaining": 1, "resetTime": "2026-01-01T00:00:00"}}`, badReset},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			quota, err := readKimi(tc.body)
			if err == nil || !strings.HasPrefix(err.Error(), tc.want) {
				t.Fatalf("reading = %+v, %v, want error %q", quota, err, tc.want)
			}
		})
	}

	_, err := readKimi(`{"note": "` + strings.Repeat("é", 300) + `"}`)
	if want := noUsage + `{"note": "` + strings.Repeat("é", 190); err == nil || err.Error() != want {
		t.Fatalf("long reply: error = %v, want its first 200 characters", err)
	}
}
