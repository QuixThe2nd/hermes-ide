package footerfmt

import (
	"math"
	"reflect"
	"sync"
	"testing"
)

func TestShortModel(t *testing.T) {
	cases := []struct {
		model, want string
	}{
		{"openai/gpt-5.4", "gpt-5.4"},
		{"anthropic/claude-sonnet-4.6", "sonnet-4.6"},
		{"claude-opus-5-5", "opus-5-5"},
		{"gpt-5.4", "gpt-5.4"},
		{"gemini-3.1-pro", "gemini-3.1-pro"},
		{"claude", "claude"},
		{"", ""},
	}
	for _, tc := range cases {
		if got := ShortModel(tc.model); got != tc.want {
			t.Errorf("ShortModel(%q) = %q, want %q", tc.model, got, tc.want)
		}
	}
}

func TestEffortShorthand(t *testing.T) {
	cases := []struct {
		effort, want string
	}{
		{"medium", "med."},
		{"minimal", "min."},
		{"low", "low"},
		{"high", "high"},
		{"xhigh", "xhigh"},
		{"off", "off"},
		{"", ""},
	}
	for _, tc := range cases {
		if got := EffortShorthand(tc.effort); got != tc.want {
			t.Errorf("EffortShorthand(%q) = %q, want %q", tc.effort, got, tc.want)
		}
	}
}

func TestModelField(t *testing.T) {
	cases := []struct {
		model, effort, want string
	}{
		{"claude-opus-5-5", "medium", "opus-5-5 (med.)"},
		{"anthropic/claude-opus-5-5", "medium", "opus-5-5 (med.)"},
		{"opus-5-5", "minimal", "opus-5-5 (min.)"},
		{"opus-5-5", "xhigh", "opus-5-5 (xhigh)"},
		{"gpt-5.4", "", "gpt-5.4"},
		{"", "medium", ""}, // no model carries no effort
	}
	for _, tc := range cases {
		if got := ModelField(tc.model, tc.effort); got != tc.want {
			t.Errorf("ModelField(%q, %q) = %q, want %q", tc.model, tc.effort, got, tc.want)
		}
	}
}

func TestFormatDuration(t *testing.T) {
	cases := []struct {
		seconds float64
		want    string
	}{
		{-1.0, ""},
		{0.4, "0.4s"},
		{9.99, "10.0s"},
		{10, "10s"},
		{42.7, "43s"},
		{60, "1m00s"},
		{125, "2m05s"},
		{3599, "59m59s"},
		{3600, "1h00m"},
		{3725, "1h02m"},
	}
	for _, tc := range cases {
		if got := FormatDuration(tc.seconds); got != tc.want {
			t.Errorf("FormatDuration(%v) = %q, want %q", tc.seconds, got, tc.want)
		}
	}
}

func fp(v float64) *float64 { return &v }
func ip(v int) *int         { return &v }

func TestToolsField(t *testing.T) {
	cases := []struct {
		name      string
		toolTime  *float64
		toolCalls *int
		want      string
	}{
		{"zero time, zero calls", fp(0.0), ip(0), "tools 0"},
		{"zero time, some calls", fp(0.0), ip(5), "tools 0"},
		{"measured time, zero calls", fp(3.1), ip(0), "tools 0"},
		{"measured time and calls", fp(3.1), ip(5), "tools 3.1s"},
		{"whole-second time", fp(15.0), ip(3), "tools 15s"},
		{"unmeasured time, zero calls", nil, ip(0), ""},
		{"unmeasured time and calls", nil, nil, ""},
		{"negative time", fp(-1.0), ip(3), ""},
		{"measured time, unmeasured calls", fp(2.5), nil, "tools 2.5s"},
	}
	for _, tc := range cases {
		if got := ToolsField(tc.toolTime, tc.toolCalls); got != tc.want {
			t.Errorf("%s: ToolsField = %q, want %q", tc.name, got, tc.want)
		}
	}
}

func TestPhaseTail(t *testing.T) {
	cases := []struct {
		name     string
		overhead *float64
		phases   map[string]float64
		want     string
	}{
		{"unmeasured overhead omitted", nil, map[string]float64{"mem": 1.0}, ""},
		{"no phases keeps legacy single other", fp(13.0), nil, "other 13s"},
		{"empty phases keeps legacy single other", fp(13.0), map[string]float64{}, "other 13s"},
		{
			"fixed order after tools",
			fp(8.8),
			map[string]float64{"save": 0.2, "compress": 5.0, "setup": 0.4, "mem": 3.2},
			"mem 3.2s · setup 0.4s · compress 5.0s · save 0.2s",
		},
		{
			"residual other renders when above threshold",
			fp(30.0),
			map[string]float64{"mem": 5.0, "setup": 4.9},
			"mem 5.0s · setup 4.9s · other 20s",
		},
		{
			"sub-threshold phase hidden but still attributed",
			fp(30.0),
			map[string]float64{"mem": 0.05, "setup": 4.9},
			"setup 4.9s · other 25s",
		},
		{
			"residual below threshold omitted",
			fp(29.05),
			map[string]float64{"mem": 5.0, "setup": 24.0},
			"mem 5.0s · setup 24s",
		},
		{
			"unknown keys ignored",
			fp(20.0),
			map[string]float64{"bogus": 5.0, "mem": 1.0},
			"mem 1.0s · other 19s",
		},
		{
			"all phases hidden still shrink the residual",
			fp(1.0),
			map[string]float64{"mem": 0.02, "setup": 0.03},
			"other 0.9s",
		},
		{"negative overhead renders nothing", fp(-2.0), nil, ""},
	}
	for _, tc := range cases {
		if got := PhaseTail(tc.overhead, tc.phases); got != tc.want {
			t.Errorf("%s: PhaseTail = %q, want %q", tc.name, got, tc.want)
		}
	}
}

func TestPhaseTailThresholdBoundary(t *testing.T) {
	at := PhaseTail(fp(1.0), map[string]float64{"mem": 0.1})
	if at != "mem 0.1s · other 0.9s" {
		t.Errorf("0.1s renders: PhaseTail = %q, want %q", at, "mem 0.1s · other 0.9s")
	}
	below := PhaseTail(fp(1.0), map[string]float64{"mem": 0.099})
	if below != "other 0.9s" {
		t.Errorf("0.099s hides: PhaseTail = %q, want %q", below, "other 0.9s")
	}
}

func TestContextPct(t *testing.T) {
	cases := []struct {
		name         string
		tokens, wind int
		want         string
	}{
		{"nominal", 230_000, 1_000_000, "23%"},
		{"rounds up", 255_000, 1_000_000, "26%"},
		{"clamps above 100", 120_000, 100_000, "100%"},
		{"clamps below 0", -5, 100, ""},
		{"no window", 10, 0, ""},
		{"zero tokens", 0, 100, "0%"},
		{"half rounds to even like Python's round", 50_000, 400_000, "12%"},
		{"half above an odd percent rounds up", 54_000, 400_000, "14%"},
	}
	for _, tc := range cases {
		if got := ContextPct(tc.tokens, tc.wind); got != tc.want {
			t.Errorf("%s: ContextPct = %q, want %q", tc.name, got, tc.want)
		}
	}
}

func TestTokenCount(t *testing.T) {
	cases := []struct {
		tokens int
		want   string
	}{
		{1, "1"},
		{999, "999"},
		{1_000, "1.0k"},
		{1_049, "1.0k"},
		{66_600, "66.6k"},
		{999_949, "999.9k"},
		{999_950, "1.0M"}, // rounds up to 1000.0k, which must read as 1.0M
		{999_999, "1.0M"},
		{1_000_000, "1.0M"},
		{1_234_567, "1.2M"},
	}
	for _, tc := range cases {
		if got := TokenCount(tc.tokens); got != tc.want {
			t.Errorf("TokenCount(%d) = %q, want %q", tc.tokens, got, tc.want)
		}
	}
}

func TestContextField(t *testing.T) {
	cases := []struct {
		name         string
		tokens, wind int
		want         string
	}{
		{"count with share of the window", 66_600, 555_000, "66.6k ctx (12%)"},
		{"small count stays an integer", 850, 100_000, "850 ctx (1%)"},
		{"over-full window clamps the share only", 120_000, 100_000, "120.0k ctx (100%)"},
		{"unknown window keeps the count", 66_600, 0, "66.6k ctx"},
		{"negative window counts as unknown", 66_600, -1, "66.6k ctx"},
		{"unmeasured tokens keep the bare percentage", 0, 100_000, "0%"},
		{"unmeasured tokens without a window", 0, 0, ""},
		{"negative sentinel", -1, 100_000, ""},
	}
	for _, tc := range cases {
		if got := ContextField(tc.tokens, tc.wind); got != tc.want {
			t.Errorf("%s: ContextField = %q, want %q", tc.name, got, tc.want)
		}
	}
}

func TestSpeedField(t *testing.T) {
	cases := []struct {
		name    string
		tokens  int
		seconds float64
		want    string
	}{
		{"integer from ten up", 360, 8, "45t/s"},
		{"exactly ten", 100, 10, "10t/s"},
		{"one decimal below ten", 74, 10, "7.4t/s"},
		{"just below ten", 994, 100, "9.9t/s"},
		{"rounds across ten without a decimal", 996, 100, "10t/s"},
		{"smallest visible speed", 1, 10, "0.1t/s"},
		{"rounds to zero", 1, 1_000, ""},
		{"no tokens", 0, 5, ""},
		{"negative tokens", -5, 5, ""},
		{"no seconds", 50, 0, ""},
		{"negative seconds", 50, -1, ""},
		{"NaN seconds", 50, math.NaN(), ""},
		{"infinite seconds", 50, math.Inf(1), ""},
		{"overflowing speed", 50, math.SmallestNonzeroFloat64, ""},
	}
	for _, tc := range cases {
		if got := SpeedField(tc.tokens, tc.seconds); got != tc.want {
			t.Errorf("%s: SpeedField = %q, want %q", tc.name, got, tc.want)
		}
	}
}

func TestCacheField(t *testing.T) {
	cases := []struct {
		name   string
		read   *int
		prompt int
		want   string
	}{
		{"hit share", ip(88), 100, "88% cache"},
		{"measured miss", ip(0), 100, "0% cache"},
		{"unreported is not a miss", nil, 100, ""},
		{"no prompt total", ip(5), 0, ""},
		{"clamps above 100", ip(120), 100, "100% cache"},
		{"clamps below 0", ip(-5), 100, "0% cache"},
	}
	for _, tc := range cases {
		if got := CacheField(tc.read, tc.prompt); got != tc.want {
			t.Errorf("%s: CacheField = %q, want %q", tc.name, got, tc.want)
		}
	}
}

func TestUsageAdd(t *testing.T) {
	cases := []struct {
		name  string
		calls []CallUsage
		speed string
		cache string
	}{
		{"calls sum before dividing", []CallUsage{
			{PromptTokens: 1_000, OutputTokens: 100, CacheReadTokens: ip(0), Seconds: 2},
			{PromptTokens: 3_000, OutputTokens: 260, CacheReadTokens: ip(3_000), Seconds: 6},
		}, "45t/s", "75% cache"},
		{"seconds without tokens do not slow the turn", []CallUsage{
			{PromptTokens: 100, OutputTokens: 100, Seconds: 2}, {PromptTokens: 100, Seconds: 50},
		}, "50t/s", ""},
		{"tokens without seconds do not speed the turn", []CallUsage{
			{PromptTokens: 100, OutputTokens: 100, Seconds: 2}, {PromptTokens: 100, OutputTokens: 900},
		}, "50t/s", ""},
		{"an unreported call after a reported one is unknown, not a miss", []CallUsage{
			{PromptTokens: 100_000, OutputTokens: 100, CacheReadTokens: ip(90_000), Seconds: 2},
			{PromptTokens: 100_000, OutputTokens: 100, Seconds: 2},
		}, "50t/s", "90% cache"},
		{"an unreported call before a reported one is unknown, not a miss", []CallUsage{
			{PromptTokens: 100_000, OutputTokens: 100, Seconds: 2},
			{PromptTokens: 100_000, OutputTokens: 100, CacheReadTokens: ip(90_000), Seconds: 2},
		}, "50t/s", "90% cache"},
		{"a reported zero stays in the denominator beside an unreported call", []CallUsage{
			{PromptTokens: 100_000, CacheReadTokens: ip(90_000)},
			{PromptTokens: 100_000},
			{PromptTokens: 100_000, CacheReadTokens: ip(0)},
		}, "", "45% cache"},
		{"a call without usage changes nothing", []CallUsage{{Seconds: 9}}, "", ""},
	}
	for _, tc := range cases {
		var turn Usage
		for _, call := range tc.calls {
			turn.Add(call)
		}
		if got := SpeedField(turn.OutputTokens, turn.RequestSeconds); got != tc.speed {
			t.Errorf("%s: speed = %q, want %q", tc.name, got, tc.speed)
		}
		if got := CacheField(turn.CacheReadTokens, turn.PromptTokens); got != tc.cache {
			t.Errorf("%s: cache = %q, want %q", tc.name, got, tc.cache)
		}
	}
}

func TestUsageAddKeepsTheCallersCounter(t *testing.T) {
	first := ip(10)
	var turn Usage
	turn.Add(CallUsage{PromptTokens: 100, CacheReadTokens: first})
	turn.Add(CallUsage{PromptTokens: 100, CacheReadTokens: ip(30)})
	if *first != 10 || *turn.CacheReadTokens != 40 {
		t.Errorf("caller counter = %d, turn = %d; want 10 and 40", *first, *turn.CacheReadTokens)
	}
}

func TestAPICallsField(t *testing.T) {
	cases := []struct {
		calls int
		want  string
	}{
		{1, "1 call"},
		{3, "3 calls"},
		{0, ""},
		{-1, ""},
	}
	for _, tc := range cases {
		if got := APICallsField(tc.calls); got != tc.want {
			t.Errorf("%d: APICallsField = %q, want %q", tc.calls, got, tc.want)
		}
	}
}

func TestFooterLine(t *testing.T) {
	cases := []struct {
		name string
		in   LineInput
		want string
	}{
		{
			"categorized remainder",
			LineInput{
				Model: "claude-opus-5-5", Effort: "medium",
				ContextTokens: 230_000, ContextLength: 1_000_000,
				TurnTime: fp(15.0), APITime: fp(11.0), ToolTime: fp(0.0), ToolCalls: ip(0),
				APICalls: 1,
				Phases:   map[string]float64{"mem": 3.2, "setup": 0.4, "save": 0.2},
			},
			"opus-5-5 (med.) · 230.0k ctx (23%) · 15s · api 11s · tools 0 · mem 3.2s · setup 0.4s · save 0.2s · other 0.2s · 1 call",
		},
		{
			"legacy single other without phases",
			LineInput{
				Model: "claude-opus-5-5", Effort: "medium",
				ContextTokens: 230_000, ContextLength: 1_000_000,
				TurnTime: fp(15.0), APITime: fp(11.0), ToolTime: fp(0.0), ToolCalls: ip(0),
				APICalls: 1,
			},
			"opus-5-5 (med.) · 230.0k ctx (23%) · 15s · api 11s · tools 0 · other 4.0s · 1 call",
		},
		{
			"unmeasured timing fields skipped",
			LineInput{Model: "m", ContextTokens: 5, ContextLength: 100, APICalls: 0},
			"m · 5 ctx (5%)",
		},
		{
			"empty when nothing has data",
			LineInput{},
			"",
		},
		{
			"multi call tool turn",
			LineInput{
				Model:         "openai/gpt-5.4",
				ContextTokens: 50_000, ContextLength: 400_000,
				TurnTime: fp(70.0), APITime: fp(42.0), ToolTime: fp(15.0), ToolCalls: ip(6),
				APICalls: 3,
			},
			"gpt-5.4 · 50.0k ctx (12%) · 1m10s · api 42s · tools 15s · other 13s · 3 calls · 6 tools",
		},
		{
			"speed and cache surround the context",
			LineInput{
				Model: "claude-opus-5-5", Effort: "high",
				ContextTokens: 66_600, ContextLength: 555_000,
				Usage: Usage{OutputTokens: 360, RequestSeconds: 8,
					PromptTokens: 100_000, CacheReadTokens: ip(88_000)},
				TurnTime: fp(10.0), APITime: fp(8.0), ToolTime: fp(1.0), ToolCalls: ip(1),
				APICalls: 2,
			},
			"opus-5-5 (high) · 45t/s · 66.6k ctx (12%) · 88% cache · 10s · api 8.0s · tools 1.0s · other 1.0s · 2 calls · 1 tool",
		},
	}
	for _, tc := range cases {
		if got := FooterLine(tc.in); got != tc.want {
			t.Errorf("%s: FooterLine = %q, want %q", tc.name, got, tc.want)
		}
	}
}

func TestParsePhases(t *testing.T) {
	got := ParsePhases(map[string]float64{
		"mem_time": 3.2, "save_time": 0.2, "api_time": 1.0,
	})
	want := map[string]float64{"mem": 3.2, "save": 0.2}
	if len(got) != len(want) {
		t.Fatalf("ParsePhases = %v, want %v", got, want)
	}
	for k, v := range want {
		if got[k] != v {
			t.Errorf("ParsePhases[%q] = %v, want %v", k, got[k], v)
		}
	}
	if ParsePhases(nil) != nil {
		t.Error("ParsePhases(nil) must be nil")
	}
	if ParsePhases(map[string]float64{"api_time": 1.0}) != nil {
		t.Error("ParsePhases without phase keys must be nil")
	}
}

func TestToolCallsField(t *testing.T) {
	cases := []struct {
		calls *int
		want  string
	}{
		{ip(1), "1 tool"},
		{ip(9), "9 tools"},
		{ip(0), ""},
		{nil, ""},
	}
	for _, tc := range cases {
		if got := ToolCallsField(tc.calls); got != tc.want {
			t.Errorf("ToolCallsField = %q, want %q", got, tc.want)
		}
	}
}

func TestFooterLinePartialTimingOmitsTail(t *testing.T) {
	// The overhead needs the full turn/api/tool triple; phases alone must
	// never conjure a tail when any timing field is unmeasured.
	in := LineInput{
		Model: "m", ContextTokens: 5, ContextLength: 100,
		TurnTime: fp(9.0),
		Phases:   map[string]float64{"mem": 3.2},
		APICalls: 1,
	}
	if got := FooterLine(in); got != "m · 5 ctx (5%) · 9.0s · 1 call" {
		t.Errorf("FooterLine = %q, want partial timing without tail", got)
	}
}

func TestPhaseTailResidualAtExactThreshold(t *testing.T) {
	// Residual exactly 0.1s renders: the threshold is inclusive. (0.2-0.1
	// is exactly the double 0.1; 1.0-0.9 is not — float subtraction decides.)
	got := PhaseTail(fp(0.2), map[string]float64{"mem": 0.1})
	if got != "mem 0.1s · other 0.1s" {
		t.Errorf("PhaseTail = %q, want %q", got, "mem 0.1s · other 0.1s")
	}
}

func TestMergePhases(t *testing.T) {
	cases := []struct {
		name           string
		gateway, agent map[string]float64
		want           map[string]float64
	}{
		{"sums shared keys", map[string]float64{"setup": 0.85, "save": 1.4},
			map[string]float64{"mem": 1.9, "setup": 0.05, "save": 0.02},
			map[string]float64{"mem": 1.9, "setup": 0.9, "save": 1.42}},
		{"agent only", nil, map[string]float64{"mem": 0.4}, map[string]float64{"mem": 0.4}},
		{"gateway only", map[string]float64{"save": 2.0}, nil, map[string]float64{"save": 2.0}},
		{"negatives ignored", map[string]float64{"save": -0.3},
			map[string]float64{"save": 0.5, "mem": -1}, map[string]float64{"save": 0.5}},
		{"zero kept as measured", map[string]float64{"setup": 0}, nil, map[string]float64{"setup": 0}},
		{"nothing measured", nil, map[string]float64{"mem": -0.1}, nil},
		{"both nil", nil, nil, nil},
	}
	for _, tc := range cases {
		assertPhases(t, "MergePhases "+tc.name, MergePhases(tc.gateway, tc.agent), tc.want)
	}
}

// assertPhases compares phase maps within float tolerance; nil and empty
// differ (nil keeps the legacy single-"other" render).
func assertPhases(t *testing.T, label string, got, want map[string]float64) {
	t.Helper()
	if (got == nil) != (want == nil) || len(got) != len(want) {
		t.Errorf("%s = %v, want %v", label, got, want)
		return
	}
	for key, w := range want {
		if math.Abs(got[key]-w) > 1e-9 {
			t.Errorf("%s[%q] = %v, want %v", label, key, got[key], w)
		}
	}
}

func TestFooterPhases(t *testing.T) {
	live := map[string]float64{"mem_time": 1.9, "setup_time": 0.05, "save_time": 0.02,
		"gateway_setup_time": 0.85, "conversation_ended_at": 100}
	cases := []struct {
		name        string
		result      map[string]float64
		turnEndedAt *float64
		want        map[string]float64
	}{
		{"gateway spans fold into setup and save", live, fp(102),
			map[string]float64{"mem": 1.9, "setup": 0.9, "save": 2.02}},
		{"no turn-end stamp measures no save span", live, nil,
			map[string]float64{"mem": 1.9, "setup": 0.9, "save": 0.02}},
		{"agent only", map[string]float64{"mem_time": 0.4}, fp(5), map[string]float64{"mem": 0.4}},
		{"stamp after turn end is dropped",
			map[string]float64{"conversation_ended_at": 6}, fp(5), nil},
		{"nothing measured", nil, fp(5), nil},
	}
	for _, tc := range cases {
		assertPhases(t, "FooterPhases "+tc.name, FooterPhases(tc.result, tc.turnEndedAt), tc.want)
	}
}

func assertTurnAccounted(t *testing.T, result map[string]float64,
	turnStartedAt, turnEndedAt, apiTime, toolTime float64, wantTail string) {
	t.Helper()
	phases := FooterPhases(result, &turnEndedAt)
	overhead := turnEndedAt - turnStartedAt - apiTime - toolTime
	if got := PhaseTail(&overhead, phases); got != wantTail {
		t.Errorf("PhaseTail = %q, want %q", got, wantTail)
	}
	accounted := apiTime + toolTime
	for _, key := range phaseOrder {
		accounted += phases[key]
	}
	turnTime := turnEndedAt - turnStartedAt
	if math.Abs(accounted-turnTime) > 1e-9 {
		t.Errorf("accounted time = %v, want turn time %v; phases=%v", accounted, turnTime, phases)
	}
}

func TestFooterPhasesCoverIntakeAndFinalizerTail(t *testing.T) {
	// turn start=10, gateway setup ends=17, conversation ends=34,
	// response ends=38. Agent save already owns its 14s finalizer span.
	result := map[string]float64{
		"gateway_setup_time":    7,
		"save_time":             14,
		"conversation_ended_at": 34,
	}
	assertTurnAccounted(t, result, 10, 38, 3, 0, "setup 7.0s · save 18s")

	in := LineInput{
		Model:     "m",
		TurnTime:  fp(28),
		APITime:   fp(3),
		ToolTime:  fp(0),
		APICalls:  1,
		Phases:    FooterPhases(result, fp(38)),
		ToolCalls: ip(0),
	}
	want := "m · 28s · api 3.0s · tools 0 · setup 7.0s · save 18s · 1 call"
	if got := FooterLine(in); got != want {
		t.Errorf("FooterLine = %q, want %q", got, want)
	}
}

func TestFooterLinePostLoopFallbackAPIIsNotSave(t *testing.T) {
	// setup=2, fallback API=6, untimed cleanup=4, response tail=1.
	// The API call remains outside both save components.
	result := map[string]float64{
		"gateway_setup_time":    2,
		"save_time":             4,
		"conversation_ended_at": 112,
	}
	assertTurnAccounted(t, result, 100, 113, 6, 0, "setup 2.0s · save 5.0s")

	in := LineInput{
		Model:     "m",
		TurnTime:  fp(13),
		APITime:   fp(6),
		ToolTime:  fp(0),
		APICalls:  1,
		Phases:    FooterPhases(result, fp(113)),
		ToolCalls: ip(0),
	}
	want := "m · 13s · api 6.0s · tools 0 · setup 2.0s · save 5.0s · 1 call"
	if got := FooterLine(in); got != want {
		t.Errorf("FooterLine = %q, want %q", got, want)
	}
}

func TestFooterPhasesConcurrentTurnInputsStayIndependent(t *testing.T) {
	tests := []struct {
		name                       string
		result                     map[string]float64
		turnStartedAt, turnEndedAt float64
		apiTime, toolTime          float64
		wantTail                   string
	}{
		{
			name: "first turn has longer intake and response drain",
			result: map[string]float64{
				"gateway_setup_time":    7,
				"save_time":             9,
				"mem_time":              5,
				"conversation_ended_at": 34,
			},
			turnStartedAt: 10,
			turnEndedAt:   38,
			apiTime:       3,
			wantTail:      "mem 5.0s · setup 7.0s · save 13s",
		},
		{
			name: "second turn has a different origin and tool phase",
			result: map[string]float64{
				"gateway_setup_time":    12,
				"save_time":             2,
				"compress_time":         3,
				"conversation_ended_at": 79,
			},
			turnStartedAt: 40,
			turnEndedAt:   82,
			apiTime:       15,
			toolTime:      7,
			wantTail:      "setup 12s · compress 3.0s · save 5.0s",
		},
	}

	var wg sync.WaitGroup
	for _, tc := range tests {
		wg.Add(1)
		go func() {
			defer wg.Done()
			assertTurnAccounted(t, tc.result, tc.turnStartedAt, tc.turnEndedAt,
				tc.apiTime, tc.toolTime, tc.wantTail)
		}()
	}
	wg.Wait()
}

func TestFooterLineWithoutResponseEndKeepsDeliveryTailOther(t *testing.T) {
	result := map[string]float64{
		"gateway_setup_time":    7,
		"save_time":             14,
		"conversation_ended_at": 34,
	}
	in := LineInput{
		Model:     "m",
		TurnTime:  fp(28),
		APITime:   fp(3),
		ToolTime:  fp(0),
		APICalls:  1,
		Phases:    FooterPhases(result, nil),
		ToolCalls: ip(0),
	}
	want := "m · 28s · api 3.0s · tools 0 · setup 7.0s · save 14s · other 4.0s · 1 call"
	if got := FooterLine(in); got != want {
		t.Errorf("FooterLine = %q, want %q", got, want)
	}
}

func TestFooterLineEarlyReturnHasNoPhaseAttribution(t *testing.T) {
	result := map[string]float64{}
	if phases := FooterPhases(result, fp(4)); phases != nil {
		t.Fatalf("FooterPhases = %v, want nil for an early return", phases)
	}
	in := LineInput{
		Model:    "m",
		TurnTime: fp(4),
		APITime:  fp(0),
		ToolTime: fp(0),
	}
	want := "m · 4.0s · api 0.0s · tools 0 · other 4.0s"
	if got := FooterLine(in); got != want {
		t.Errorf("FooterLine = %q, want %q", got, want)
	}
}

func TestFooterPhasesDoesNotMutateOrAliasTurnResult(t *testing.T) {
	result := map[string]float64{
		"gateway_setup_time":    2,
		"save_time":             2,
		"conversation_ended_at": 12,
	}
	original := make(map[string]float64, len(result))
	for key, value := range result {
		original[key] = value
	}

	phases := FooterPhases(result, fp(15))
	if !reflect.DeepEqual(result, original) {
		t.Fatalf("FooterPhases mutated result: got %v, want %v", result, original)
	}
	// A renderer may normalize its own phase map; that must not poison a
	// later consumer of the same immutable per-turn result.
	delete(phases, "setup")
	phases["save"] = 99
	fresh := FooterPhases(result, fp(15))
	want := map[string]float64{"setup": 2, "save": 5}
	if !reflect.DeepEqual(fresh, want) {
		t.Errorf("fresh FooterPhases = %v, want %v", fresh, want)
	}
	line := LineInput{
		Model: "m", TurnTime: fp(15), APITime: fp(8), ToolTime: fp(0),
		APICalls: 1, Phases: fresh, ToolCalls: ip(0),
	}
	wantLine := "m · 15s · api 8.0s · tools 0 · setup 2.0s · save 5.0s · 1 call"
	if got := FooterLine(line); got != wantLine {
		t.Errorf("FooterLine = %q, want %q", got, wantLine)
	}
}

func TestFooterLineNegativeIntakeFallsBackToOther(t *testing.T) {
	result := map[string]float64{
		"gateway_setup_time":    -4,
		"conversation_ended_at": 10,
	}
	in := LineInput{
		Model:     "m",
		TurnTime:  fp(12),
		APITime:   fp(6),
		ToolTime:  fp(0),
		APICalls:  1,
		Phases:    FooterPhases(result, fp(12)),
		ToolCalls: ip(0),
	}
	// Invalid clock data is omitted, not rendered as negative setup. The
	// response tail is save; only the unclaimable four seconds stay in other.
	want := "m · 12s · api 6.0s · tools 0 · save 2.0s · other 4.0s · 1 call"
	if got := FooterLine(in); got != want {
		t.Errorf("FooterLine = %q, want %q", got, want)
	}
}

func TestFooterLineWithGatewayPhases(t *testing.T) {
	// The live footer's bare "other 4.4s" splits into mem/setup/save; every
	// other segment is identical to the legacy render.
	result := map[string]float64{"mem_time": 1.9, "setup_time": 0.05, "compress_time": 0,
		"save_time": 0.02, "gateway_setup_time": 0.85, "conversation_ended_at": 50}
	calls := 0
	in := LineInput{Model: "claude-opus-5-5", ContextTokens: 1900, ContextLength: 10000,
		TurnTime: fp(15.4), APITime: fp(11), ToolTime: fp(0), ToolCalls: &calls, APICalls: 1}
	if got, want := FooterLine(in), "opus-5-5 · 1.9k ctx (19%) · 15s · api 11s · tools 0 · other 4.4s · 1 call"; got != want {
		t.Errorf("legacy FooterLine = %q, want %q", got, want)
	}
	in.Phases = FooterPhases(result, fp(51.4))
	want := "opus-5-5 · 1.9k ctx (19%) · 15s · api 11s · tools 0 · mem 1.9s · setup 0.9s · save 1.4s · other 0.2s · 1 call"
	if got := FooterLine(in); got != want {
		t.Errorf("FooterLine = %q, want %q", got, want)
	}
}

func TestMergePhasesFeedsPhaseTail(t *testing.T) {
	// The merged map attributes the gateway's spans; only the true residual
	// stays "other" (15.4 turn - 11 api - 0 tools - 1.9 - 0.9 - 1.42).
	phases := MergePhases(map[string]float64{"setup": 0.85, "save": 1.4},
		map[string]float64{"mem": 1.9, "setup": 0.05, "compress": 0, "save": 0.02})
	want := "mem 1.9s · setup 0.9s · save 1.4s · other 0.2s"
	if got := PhaseTail(fp(4.4), phases); got != want {
		t.Errorf("PhaseTail = %q, want %q", got, want)
	}
}
