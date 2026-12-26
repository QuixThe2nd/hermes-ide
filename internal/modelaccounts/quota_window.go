package modelaccounts

import (
	"encoding/json"
	"fmt"
	"math"
)

const (
	minuteSeconds = 60.0
	hourSeconds   = 60 * minuteSeconds
	daySeconds    = 24 * hourSeconds
	weekSeconds   = 7 * daySeconds
)

// QuotaReset is one quota window counting down to its reset. Window is that
// same window as the provider's response stated it, so the length shown beside
// the countdown can never belong to another window; Source names its shape.
type QuotaReset struct {
	Seconds float64         `json:"reset_seconds"`
	Source  string          `json:"source"`
	Window  json.RawMessage `json:"window"`
}

// Label renders the countdown with the length of its window ("2h/5h"), or
// alone ("2h left") when the response does not state that length.
func (r QuotaReset) Label() string {
	left := countdown(r.Seconds)
	if length := lengthLabel(r.windowSeconds()); length != "" {
		return left + "/" + length
	}
	return left + " left"
}

func (r QuotaReset) windowSeconds() float64 {
	read, ok := windowReaders[r.Source]
	if !ok {
		return 0
	}
	return read(r.Window)
}

// windowReaders maps a source to its reader: the window's length in seconds,
// or 0 when the response does not state one.
var windowReaders = map[string]func(json.RawMessage) float64{
	"anthropic": windowReader(anthropicWindowSeconds),
	"codex":     windowReader(func(w codexWindow) float64 { return w.LimitWindowSeconds }),
	"kimi":      windowReader(kimiUsage.windowSeconds),
	"zai":       windowReader(func(l zaiLimit) float64 { return l.Number * zaiUnitSeconds[l.Unit] }),
	"grok":      windowReader(grokPeriod.windowSeconds),
	"route":     windowReader(func(b quotaBody) float64 { return b.WindowSeconds }),
}

// windowReader decodes one source's shape. A window that does not decode
// states no length: the length is optional and must never cost the reading.
func windowReader[T any](seconds func(T) float64) func(json.RawMessage) float64 {
	return func(raw json.RawMessage) float64 {
		var window T
		if err := json.Unmarshal(raw, &window); err != nil {
			return 0
		}
		return seconds(window)
	}
}

// anthropicWindowSeconds reads the usage payload's key for the window.
func anthropicWindowSeconds(name string) float64 {
	return map[string]float64{"five_hour": 5 * hourSeconds, "seven_day": weekSeconds}[name]
}

type codexWindow struct {
	LimitWindowSeconds float64 `json:"limit_window_seconds"`
}

// kimiUsage is the displayed usage object plus the limits list beside it.
type kimiUsage struct {
	Usage struct {
		ResetTime string `json:"resetTime"`
	} `json:"usage"`
	Limits []struct {
		Window struct {
			Duration float64 `json:"duration"`
			TimeUnit string  `json:"timeUnit"`
		} `json:"window"`
		Detail struct {
			ResetTime string `json:"resetTime"`
		} `json:"detail"`
	} `json:"limits"`
}

var kimiUnitSeconds = map[string]float64{
	"TIME_UNIT_SECOND": 1,
	"TIME_UNIT_MINUTE": minuteSeconds,
	"TIME_UNIT_HOUR":   hourSeconds,
	"TIME_UNIT_DAY":    daySeconds,
	"TIME_UNIT_WEEK":   weekSeconds,
}

// windowSeconds takes the length of the one limits entry that resets with the
// displayed usage, which states none itself. No such entry, or several, leaves
// it unknown. litellm_quota_proxy._kimi_window_seconds applies the same rule.
func (k kimiUsage) windowSeconds() float64 {
	matches, seconds := 0, 0.0
	for _, limit := range k.Limits {
		if limit.Detail.ResetTime == "" || limit.Detail.ResetTime != k.Usage.ResetTime {
			continue
		}
		matches++
		seconds = limit.Window.Duration * kimiUnitSeconds[limit.Window.TimeUnit]
	}
	if matches != 1 {
		return 0
	}
	return seconds
}

type zaiLimit struct {
	Unit   int     `json:"unit"`
	Number float64 `json:"number"`
}

// zaiUnitSeconds holds only the unit codes whose meaning is established:
// 3 counts hours and 6 counts weeks.
var zaiUnitSeconds = map[int]float64{3: hourSeconds, 6: weekSeconds}

// grokPeriod is the billing config's usage period next to the reset the row
// counts down to, all epoch seconds with 0 for absent.
type grokPeriod struct {
	Start   float64 `json:"start"`
	End     float64 `json:"end"`
	ResetAt float64 `json:"reset_at"`
}

func (g grokPeriod) windowSeconds() float64 {
	if g.Start <= 0 || g.End != g.ResetAt {
		return 0
	}
	return g.End - g.Start
}

// countdown matches core._reset_countdown: days from two days out, then hours,
// then minutes, rounded up.
func countdown(seconds float64) string {
	switch {
	case seconds >= 2*daySeconds:
		return fmt.Sprintf("%.0fd", math.Ceil(seconds/daySeconds))
	case seconds >= hourSeconds:
		return fmt.Sprintf("%.0fh", math.Ceil(seconds/hourSeconds))
	default:
		return fmt.Sprintf("%.0fm", math.Max(1, math.Ceil(seconds/minuteSeconds)))
	}
}

// lengthLabel names a window length in the largest unit that states it
// exactly; "" when there is no length or no unit does.
func lengthLabel(seconds float64) string {
	if seconds <= 0 {
		return ""
	}
	for _, unit := range []struct {
		seconds float64
		suffix  string
	}{{daySeconds, "d"}, {hourSeconds, "h"}, {minuteSeconds, "m"}} {
		if math.Mod(seconds, unit.seconds) == 0 {
			return fmt.Sprintf("%.0f%s", seconds/unit.seconds, unit.suffix)
		}
	}
	return ""
}
