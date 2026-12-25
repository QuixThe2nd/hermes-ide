// Package footerfmt holds the pure formatting rules of the gateway
// runtime-metadata footer. It is the Go twin of
// gateway/runtime_footer.py — same rules, independently tested. Production
// Python never calls it; deployments (pip, docker) carry no Go toolchain. It
// exists so the footer format rules have a second, line-balance-accounted
// implementation (see internal/citationstrip for the pattern).
//
// Rules (shared with the Python twin):
//   - ShortModel drops a trailing vendor path segment ("openai/gpt-5.4" →
//     "gpt-5.4") and then the Anthropic maker prefix ("claude-opus-5-5" →
//     "opus-5-5"). Names without either prefix are unchanged: "gpt-5.4",
//     "gemini-3.1-pro", and a bare "claude" stay as they are.
//   - The reasoning effort renders as a parenthesized shorthand riding the
//     model field: "medium" → "med.", "minimal" → "min.", every other level
//     ("low", "high", "xhigh", "off") verbatim. No model → no effort.
//   - The tool-time segment renders "tools 0" when the turn made zero tool
//     calls or the measured time is exactly zero; otherwise "tools " plus the
//     human-friendly duration. An unmeasured (nil) or negative time renders
//     nothing — the segment is omitted, never "tools ?s".
//   - The overhead remainder splits into measured phase categories
//     (PhaseTail): mem, setup, compress, save render in that fixed order
//     after tools, each only at/above 0.1s but always subtracted from the
//     residual; the residual "other" renders only at/above 0.1s. With no
//     measured phase the legacy single "other" segment renders instead.
//   - MergePhases folds the gateway's own setup/save spans into the agent's
//     buckets by per-key sum before PhaseTail; negative values never count.
//   - Speed ("45t/s") and cache share ("88% cache") come from one turn's
//     summed main-model usage (Usage.Add). Speed is request throughput: the
//     first-token wait counts, tools and failed attempts do not. The cache
//     share covers only the calls that reported a cache counter: a reported
//     miss renders "0% cache", an unreported counter is unknown rather than a
//     miss, and a turn without any reported counter omits the field.
//   - Context renders the measured prompt size with its share of the window:
//     "66.6k ctx (12%)", or "66.6k ctx" when the window is unknown.
package footerfmt

import (
	"fmt"
	"math"
	"strings"
)

const makerPrefix = "claude-"

// phaseMinSeconds mirrors _PHASE_MIN_SECONDS: categories and the residual
// "other" render only once they reach this threshold.
const phaseMinSeconds = 0.1

// phaseOrder mirrors _PHASE_ORDER: the fixed render order of the measured
// phase categories after the tools segment.
var phaseOrder = []string{"mem", "setup", "compress", "save"}

var effortShort = map[string]string{
	"medium":  "med.",
	"minimal": "min.",
}

// ShortModel shortens a model name for the footer: vendor path segment and
// Anthropic maker prefix dropped. The empty string stays empty.
func ShortModel(model string) string {
	if model == "" {
		return ""
	}
	short := model
	if i := strings.LastIndex(short, "/"); i >= 0 {
		short = short[i+1:]
	}
	if len(short) > len(makerPrefix) && strings.HasPrefix(short, makerPrefix) {
		return short[len(makerPrefix):]
	}
	return short
}

// EffortShorthand maps a reasoning effort to its footer shorthand. Unknown
// levels pass through verbatim; the empty effort stays empty.
func EffortShorthand(effort string) string {
	if effort == "" {
		return ""
	}
	if short, ok := effortShort[effort]; ok {
		return short
	}
	return effort
}

// ModelField renders the leading model segment, optionally carrying the
// effort shorthand: "opus-5-5 (med.)". Without an effort it is the bare
// short model; without a model it is "" (and then carries no effort either).
func ModelField(model, effort string) string {
	name := ShortModel(model)
	if name == "" {
		return ""
	}
	if tag := EffortShorthand(effort); tag != "" {
		return name + " (" + tag + ")"
	}
	return name
}

// FormatDuration humanizes a duration the way the footer does:
// 0.4s, 12s, 2m05s, 1h23m. A negative input renders "" (omitted).
func FormatDuration(seconds float64) string {
	if seconds < 0 {
		return ""
	}
	if seconds < 10 {
		return fmt.Sprintf("%.1fs", seconds)
	}
	if seconds < 60 {
		return fmt.Sprintf("%.0fs", seconds)
	}
	total := int(seconds)
	m, s := total/60, total%60
	if m < 60 {
		return fmt.Sprintf("%dm%02ds", m, s)
	}
	return fmt.Sprintf("%dh%02dm", m/60, m%60)
}

// ToolsField renders the tool-time segment. A nil toolTime (unmeasured) or a
// negative one renders "" (segment omitted). Zero tool calls — or an exactly
// zero measurement — render "tools 0"; anything else is "tools " plus
// FormatDuration. A nil toolCalls means the count was not measured and never
// forces the zero form on its own.
func ToolsField(toolTime *float64, toolCalls *int) string {
	if toolTime == nil || *toolTime < 0 {
		return ""
	}
	if *toolTime == 0 || (toolCalls != nil && *toolCalls == 0) {
		return "tools 0"
	}
	return "tools " + FormatDuration(*toolTime)
}

// PhaseTail renders the overhead remainder as measured phase categories.
//
// A nil overhead (unmeasured) renders "" — segment omitted. A nil or empty
// phases map keeps the legacy single "other" render for older callers. With
// measured phases, each category in phaseOrder renders "key duration" only
// once it reaches phaseMinSeconds, but every measured value (even negative
// ones, clamped to zero) is subtracted from the overhead first, so
// sub-threshold time shrinks the residual instead of hiding inside it. The
// residual "other" renders last, again only at/above the threshold.
// Unknown phase keys are ignored, exactly like the Python twin.
func PhaseTail(overhead *float64, phases map[string]float64) string {
	if overhead == nil {
		return ""
	}
	if len(phases) == 0 {
		return labeled("other", *overhead)
	}
	var segments []string
	attributed := 0.0
	for _, key := range phaseOrder {
		seconds, ok := phases[key]
		if !ok {
			continue
		}
		attributed += math.Max(0, seconds)
		if seconds >= phaseMinSeconds {
			segments = append(segments, labeled(key, seconds))
		}
	}
	residual := math.Max(0, *overhead-attributed)
	if residual >= phaseMinSeconds {
		segments = append(segments, labeled("other", residual))
	}
	return strings.Join(segments, " · ")
}

// labeled renders "prefix duration", or "" when the duration itself renders
// empty (negative input) — the _labeled twin.
func labeled(prefix string, seconds float64) string {
	duration := FormatDuration(seconds)
	if duration == "" {
		return ""
	}
	return prefix + " " + duration
}

// LineInput carries the fields a gateway turn measures for the footer line.
// Pointer fields distinguish "unmeasured" (nil) from a real zero, mirroring
// the Python keyword arguments of format_runtime_footer.
type LineInput struct {
	Model         string
	Effort        string
	ContextTokens int
	ContextLength int
	TurnTime      *float64
	APITime       *float64
	ToolTime      *float64
	ToolCalls     *int
	APICalls      int
	Phases        map[string]float64
	Usage         Usage
}

// ContextPct renders the context-percentage field: 0–100, rounded, with "%".
// A non-positive window (or negative tokens) omits the field — the Python
// twin never renders "?%".
func ContextPct(tokens, window int) string {
	if window <= 0 || tokens < 0 {
		return ""
	}
	return percent(float64(tokens) / float64(window))
}

// percent renders a share as "0%" to "100%". Half-to-even matches the Python
// twin's round(): 12.5 renders 12%.
func percent(share float64) string {
	return fmt.Sprintf("%.0f%%", math.Max(0, math.Min(100, math.RoundToEven(share*100))))
}

// TokenCount renders a token count: the plain integer below 1000, then one
// decimal of k or M. A count that would round to "1000.0k" moves up to "1.0M".
func TokenCount(tokens int) string {
	if tokens < 1000 {
		return fmt.Sprintf("%d", tokens)
	}
	if text := fmt.Sprintf("%.1f", float64(tokens)/1e3); text != "1000.0" && tokens < 1e6 {
		return text + "k"
	}
	return fmt.Sprintf("%.1fM", float64(tokens)/1e6)
}

// ContextField renders the prompt size and its share of the window. Without a
// measured count it falls back to the bare ContextPct.
func ContextField(tokens, window int) string {
	pct := ContextPct(tokens, window)
	if tokens <= 0 {
		return pct
	}
	text := TokenCount(tokens) + " ctx"
	if pct != "" {
		text += " (" + pct + ")"
	}
	return text
}

// CallUsage is one successful main-model request as its provider reported it.
// OutputTokens already includes reasoning; PromptTokens includes cached
// tokens. A nil CacheReadTokens means the provider reported no cache data.
type CallUsage struct {
	PromptTokens    int
	OutputTokens    int
	CacheReadTokens *int
	Seconds         float64
}

// Usage sums one turn's calls, mirroring agent/turn_usage_metrics.py.
// PromptTokens and CacheReadTokens are the two sides of the cache share, so
// both cover only the calls that reported a cache counter.
type Usage struct {
	OutputTokens    int
	RequestSeconds  float64
	PromptTokens    int
	CacheReadTokens *int
}

// Add folds one call into the turn. Output tokens and seconds count only as a
// pair, so a call missing either side cannot skew the speed. Prompt tokens
// count only beside a reported cache counter, so a call without one cannot
// pass for a miss.
func (u *Usage) Add(call CallUsage) {
	if call.OutputTokens > 0 && call.Seconds > 0 {
		u.OutputTokens += call.OutputTokens
		u.RequestSeconds += call.Seconds
	}
	if call.CacheReadTokens != nil {
		u.PromptTokens += max(0, call.PromptTokens)
		total := max(0, *call.CacheReadTokens)
		if u.CacheReadTokens != nil {
			total += *u.CacheReadTokens
		}
		u.CacheReadTokens = &total
	}
}

// SpeedField renders tokens per request second: an integer from 10 up, one
// decimal below. Unmeasured, non-finite and rounds-to-zero speeds render "".
func SpeedField(tokens int, seconds float64) string {
	if tokens <= 0 || !(seconds > 0) {
		return ""
	}
	speed := float64(tokens) / seconds
	if math.IsInf(speed, 0) {
		return ""
	}
	text := fmt.Sprintf("%.1f", speed)
	if text == "0.0" {
		return ""
	}
	if speed >= 10 || text == "10.0" {
		text = fmt.Sprintf("%.0f", speed)
	}
	return text + "t/s"
}

// CacheField renders the cached share of the prompt tokens of the calls that
// reported a cache counter. A nil read count (no provider reported one) or an
// empty prompt omits the field.
func CacheField(read *int, prompt int) string {
	if read == nil || prompt <= 0 {
		return ""
	}
	return percent(float64(*read)/float64(prompt)) + " cache"
}

// APICallsField renders the call-count field: "1 call", "3 calls". Zero or
// negative counts omit the field, matching api_calls_field.
func APICallsField(calls int) string {
	if calls <= 0 {
		return ""
	}
	if calls == 1 {
		return "1 call"
	}
	return fmt.Sprintf("%d calls", calls)
}

// overhead derives the remainder from the turn/api/tool triple. A nil member
// means unmeasured and yields nil — the phase tail then renders nothing.
func overhead(turn, api, tool *float64) *float64 {
	if turn == nil || api == nil || tool == nil {
		return nil
	}
	v := math.Max(0, *turn-*api-*tool)
	return &v
}

// FooterLine composes the full runtime-metadata footer in field order:
// model (with effort), speed, context, cache share, turn/api/tool durations,
// the measured phase tail, then the call counts. Fields without data are
// skipped and the non-empty segments join with " · " — the
// format_runtime_footer twin over the default field set.
func FooterLine(in LineInput) string {
	var segments []string
	add := func(s string) {
		if s != "" {
			segments = append(segments, s)
		}
	}
	add(ModelField(in.Model, in.Effort))
	add(SpeedField(in.Usage.OutputTokens, in.Usage.RequestSeconds))
	add(ContextField(in.ContextTokens, in.ContextLength))
	add(CacheField(in.Usage.CacheReadTokens, in.Usage.PromptTokens))
	if in.TurnTime != nil {
		add(FormatDuration(*in.TurnTime))
	}
	if in.APITime != nil {
		add(labeled("api", *in.APITime))
	}
	add(ToolsField(in.ToolTime, in.ToolCalls))
	add(PhaseTail(overhead(in.TurnTime, in.APITime, in.ToolTime), in.Phases))
	add(APICallsField(in.APICalls))
	add(ToolCallsField(in.ToolCalls))
	return strings.Join(segments, " · ")
}

// ToolCallsField renders the tool-call-count field: "1 tool", "9 tools".
// An unmeasured (nil) count or a non-positive one omits the field —
// tool_calls_field twin. It never forces ToolsField's zero form; that is
// ToolsField's own rule.
func ToolCallsField(calls *int) string {
	if calls == nil || *calls <= 0 {
		return ""
	}
	if *calls == 1 {
		return "1 tool"
	}
	return fmt.Sprintf("%d tools", *calls)
}

// ParsePhases mirrors phase_times_from_result: pull the measured phase
// seconds out of a result-shaped map with "<key>_time" keys, ignoring
// non-numeric values. Returns nil when nothing was measured so callers keep
// the legacy single-"other" render.
func ParsePhases(result map[string]float64) map[string]float64 {
	phases := make(map[string]float64)
	for _, key := range phaseOrder {
		if v, ok := result[key+"_time"]; ok {
			phases[key] = v
		}
	}
	if len(phases) == 0 {
		return nil
	}
	return phases
}

// MergePhases mirrors the merge step of footer_phase_times: the gateway's own
// phase seconds (pre-run setup, post-run save) and the agent's measured
// buckets summed per key into one map for PhaseTail. Nil maps and negative
// values contribute nothing (a negative span is a clock artifact, never time
// to attribute). Returns nil when nothing contributed so callers keep the
// legacy single-"other" render.
func MergePhases(gateway, agent map[string]float64) map[string]float64 {
	merged := make(map[string]float64)
	for _, phases := range []map[string]float64{gateway, agent} {
		for key, seconds := range phases {
			if seconds >= 0 {
				merged[key] += seconds
			}
		}
	}
	if len(merged) == 0 {
		return nil
	}
	return merged
}

// FooterPhases mirrors footer_phase_times: the footer's phase map for one
// gateway turn. The gateway's pre-conversation span ("gateway_setup_time":
// inbound intake, agent build, history load) joins the agent's setup bucket;
// agent save includes exclusive post-loop finalization work. Given the
// perf-counter stamp the gateway's turn time ends at, the span from
// "conversation_ended_at" to it (stream drain, final-delivery bookkeeping)
// joins save without overlapping api/tool/agent-phase time. A nil turnEndedAt
// (or no conversation stamp) measures no save span; a later conversation stamp
// yields a negative span that MergePhases drops.
func FooterPhases(result map[string]float64, turnEndedAt *float64) map[string]float64 {
	gateway := make(map[string]float64)
	if setup, ok := result["gateway_setup_time"]; ok {
		gateway["setup"] = setup
	}
	if endedAt, ok := result["conversation_ended_at"]; ok && turnEndedAt != nil {
		gateway["save"] = *turnEndedAt - endedAt
	}
	return MergePhases(gateway, ParsePhases(result))
}
