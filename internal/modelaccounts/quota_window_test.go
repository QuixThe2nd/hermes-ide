package modelaccounts

import (
	"encoding/json"
	"testing"
)

const (
	testHour = 3600.0
	testDay  = 24 * testHour
)

// Each provider states its window length in its own field; whatever the
// response leaves unstated keeps the plain countdown.
func TestQuotaResetLabelBySource(t *testing.T) {
	const kimiWeekly = `"usage": {"limit": 100, "used": 39, "resetTime": "2030-01-05T00:00:00Z"}`
	cases := []struct {
		name    string
		source  string
		window  string
		seconds float64
		want    string
	}{
		{"anthropic 5h window", "anthropic", `"five_hour"`, 39 * 60, "39m/5h"},
		{"anthropic weekly window", "anthropic", `"seven_day"`, 4 * testDay, "4d/7d"},
		{"anthropic other window", "anthropic", `"seven_day_opus"`, 4 * testDay, "4d left"},

		{"codex weekly window", "codex", `{"used_percent": 2, "limit_window_seconds": 604800}`, 7 * testDay, "7d/7d"},
		{"codex 5h window", "codex", `{"limit_window_seconds": 18000}`, 2 * testHour, "2h/5h"},
		{"codex length absent", "codex", `{"used_percent": 2}`, 7 * testDay, "7d left"},
		{"codex length null", "codex", `{"limit_window_seconds": null}`, 7 * testDay, "7d left"},
		{"codex length not a number", "codex", `{"limit_window_seconds": "weekly"}`, 7 * testDay, "7d left"},
		{"codex length zero", "codex", `{"limit_window_seconds": 0}`, 7 * testDay, "7d left"},
		{"codex length negative", "codex", `{"limit_window_seconds": -18000}`, testHour, "1h left"},

		{"kimi entry is the displayed usage", "kimi", `{` + kimiWeekly + `, "limits": [
			{"window": {"duration": 300, "timeUnit": "TIME_UNIT_MINUTE"}, "detail": {"resetTime": "2030-01-05T00:00:00Z"}}]}`,
			2 * testHour, "2h/5h"},
		{"kimi entry in days", "kimi", `{` + kimiWeekly + `, "limits": [
			{"window": {"duration": 300, "timeUnit": "TIME_UNIT_MINUTE"}, "detail": {"resetTime": "2030-01-01T03:00:00Z"}},
			{"window": {"duration": 7, "timeUnit": "TIME_UNIT_DAY"}, "detail": {"resetTime": "2030-01-05T00:00:00Z"}}]}`,
			4 * testDay, "4d/7d"},
		{"kimi entry is another window", "kimi", `{` + kimiWeekly + `, "limits": [
			{"window": {"duration": 300, "timeUnit": "TIME_UNIT_MINUTE"}, "detail": {"resetTime": "2030-01-01T03:00:00Z"}}]}`,
			4 * testDay, "4d left"},
		{"kimi unrecognised unit", "kimi", `{` + kimiWeekly + `, "limits": [
			{"window": {"duration": 1, "timeUnit": "TIME_UNIT_MONTH"}, "detail": {"resetTime": "2030-01-05T00:00:00Z"}}]}`,
			4 * testDay, "4d left"},
		{"kimi two entries claim the usage", "kimi", `{` + kimiWeekly + `, "limits": [
			{"window": {"duration": 5, "timeUnit": "TIME_UNIT_HOUR"}, "detail": {"resetTime": "2030-01-05T00:00:00Z"}},
			{"window": {"duration": 7, "timeUnit": "TIME_UNIT_DAY"}, "detail": {"resetTime": "2030-01-05T00:00:00Z"}}]}`,
			4 * testDay, "4d left"},
		{"kimi duration not a number", "kimi", `{` + kimiWeekly + `, "limits": [
			{"window": {"duration": "300", "timeUnit": "TIME_UNIT_MINUTE"}, "detail": {"resetTime": "2030-01-05T00:00:00Z"}}]}`,
			4 * testDay, "4d left"},
		{"kimi no limits", "kimi", `{` + kimiWeekly + `, "limits": null}`, 4 * testDay, "4d left"},
		{"kimi no reset times to match", "kimi", `{"usage": {}, "limits": [
			{"window": {"duration": 5, "timeUnit": "TIME_UNIT_HOUR"}, "detail": {}}]}`, testHour, "1h left"},
		{"kimi statement absent", "kimi", `null`, 4 * testDay, "4d left"},

		{"zai hours", "zai", `{"unit": 3, "number": 5, "percentage": 1}`, 2 * testHour, "2h/5h"},
		{"zai weeks", "zai", `{"unit": 6, "number": 1, "percentage": 1}`, 4 * testDay, "4d/7d"},
		{"zai undocumented unit", "zai", `{"unit": 5, "number": 1}`, 4 * testDay, "4d left"},
		{"zai unit without number", "zai", `{"unit": 6}`, 4 * testDay, "4d left"},

		{"grok stated period", "grok", `{"start": 1700000000, "end": 1700604800, "reset_at": 1700604800}`, 4 * testDay, "4d/7d"},
		{"grok period is not the displayed one", "grok", `{"start": 1700000000, "end": 1700604800, "reset_at": 1702592000}`, 4 * testDay, "4d left"},
		{"grok start absent", "grok", `{"start": 0, "end": 1700604800, "reset_at": 1700604800}`, 4 * testDay, "4d left"},
		{"grok no period", "grok", `{"start": 0, "end": 0, "reset_at": 1700604800}`, 4 * testDay, "4d left"},

		{"unknown source", "elsewhere", `{"limit_window_seconds": 604800}`, 4 * testDay, "4d left"},
		{"no window", "codex", ``, 4 * testDay, "4d left"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			reset := QuotaReset{Seconds: tc.seconds, Source: tc.source, Window: json.RawMessage(tc.window)}
			if got := reset.Label(); got != tc.want {
				t.Fatalf("Label() = %q, want %q", got, tc.want)
			}
		})
	}
}

// The countdown keeps the steps of core._reset_countdown: days from two days
// out, then hours, then minutes, always rounded up and never below 1m.
func TestQuotaResetLabelCountdownSteps(t *testing.T) {
	cases := []struct {
		seconds float64
		want    string
	}{
		{7 * testDay, "7d/7d"},
		{2*testDay + 1, "3d/7d"},
		{2 * testDay, "2d/7d"},
		{2*testDay - 1, "48h/7d"},
		{25 * testHour, "25h/7d"},
		{testHour, "1h/7d"},
		{testHour - 1, "60m/7d"},
		{61, "2m/7d"},
		{0, "1m/7d"},
		{-5, "1m/7d"},
	}
	for _, tc := range cases {
		reset := QuotaReset{Seconds: tc.seconds, Source: "anthropic", Window: json.RawMessage(`"seven_day"`)}
		if got := reset.Label(); got != tc.want {
			t.Errorf("Label() at %vs = %q, want %q", tc.seconds, got, tc.want)
		}
	}
}

// A length is shown in the largest unit that states it exactly, so a rounded
// length never reads as a stated one.
func TestQuotaResetLabelLengthUnits(t *testing.T) {
	cases := []struct {
		length string
		want   string
	}{
		{"2592000", "1h/30d"},
		{"86400", "1h/1d"},
		{"129600", "1h/36h"},
		{"5400", "1h/90m"},
		{"90", "1h left"},
	}
	for _, tc := range cases {
		reset := QuotaReset{Seconds: testHour, Source: "codex", Window: json.RawMessage(`{"limit_window_seconds": ` + tc.length + `}`)}
		if got := reset.Label(); got != tc.want {
			t.Errorf("Label() for length %s = %q, want %q", tc.length, got, tc.want)
		}
	}
}
