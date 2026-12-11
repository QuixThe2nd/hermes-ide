// Package opencodeagent is the Go twin of the OpenCode delegate runner in
// QuixThe2nd/hermes-ide: model normalization, headless argv construction, and
// JSONL event parsing implemented by tools/opencode_agent_tool.py
// (normalize_opencode_model, delegate_opencode_agent's command, and
// parse_opencode_log). Same rules, independently tested. Production Python
// never imports or shells out to it; it exists so the runner contract has a
// second, line-balance-accounted implementation, the same arrangement as
// internal/delegationcontrol and internal/claudetransport.
package opencodeagent

import (
	"bufio"
	"encoding/json"
	"fmt"
	"io"
	"strconv"
	"strings"
)

// GoProviderPrefix is the provider bare model ids resolve to. The free models
// the model allowlist permits (subq-savant-1.4-free, beam-contributor,
// iceman-contributor-free) live under this provider.
const GoProviderPrefix = "opencode-go"

// Denial is one permission refusal surfaced by a tool event: the tool that
// was refused and the provider's message explaining why.
type Denial struct {
	Tool    string
	Message string
}

// Run is the parsed result of one headless OpenCode run: the assistant text
// joined from text parts, summed step_finish cost/tokens, the tools that
// completed, the permission denials, and the model identifiers seen on the
// stream.
type Run struct {
	CostUSD      float64
	InputTokens  int
	OutputTokens int
	TotalTokens  int
	Text         string
	Tools        []string
	Denials      []Denial
	ModelsUsed   []string
}

// denialMarkers are the state/status spellings treated as a permission
// denial, compared after lowercasing and folding spaces/hyphens to
// underscores. A completed tool is never a denial.
var denialMarkers = map[string]bool{
	"denied":            true,
	"deny":              true,
	"rejected":          true,
	"permission_denied": true,
}

// NormalizeModel resolves a requested model id. An empty (or whitespace-only)
// value falls back to the caller-supplied default. A bare id without a slash
// resolves to the opencode-go provider; anything already carrying a slash is
// a qualified provider/model id and passes through unchanged.
func NormalizeModel(model, fallback string) string {
	value := strings.TrimSpace(model)
	if value == "" {
		return fallback
	}
	if !strings.Contains(value, "/") {
		return GoProviderPrefix + "/" + value
	}
	return value
}

// BuildArgv renders the argv for a headless run:
//
//	run --format json --model <model> [--dir <workdir>] [--continue <id>] <prompt>
//
// model is expected to be normalized already. workdir and sessionID are
// optional and omitted when empty; options precede the prompt so the order is
// deterministic for a given input.
func BuildArgv(model, prompt, workdir, sessionID string) []string {
	argv := []string{"run", "--format", "json", "--model", model}
	if strings.TrimSpace(workdir) != "" {
		argv = append(argv, "--dir", workdir)
	}
	if strings.TrimSpace(sessionID) != "" {
		argv = append(argv, "--continue", sessionID)
	}
	return append(argv, prompt)
}

// ParseEvents decodes an OpenCode JSONL stream. Unknown event types, blank
// lines, non-object JSON, and malformed lines are ignored rather than raised;
// only a genuine reader failure is returned. Text parts are trimmed and joined
// with newlines, step_finish cost and token fields are summed, completed tool
// names are collected once, and denial-marked tool events become Denial
// records.
func ParseEvents(r io.Reader) (Run, error) {
	var run Run
	if r == nil {
		return run, nil
	}
	var texts []string
	scanner := bufio.NewScanner(r)
	scanner.Buffer(make([]byte, 64*1024), 4*1024*1024)
	for scanner.Scan() {
		parseEventLine(strings.TrimSpace(scanner.Text()), &run, &texts)
	}
	if err := scanner.Err(); err != nil {
		return run, err
	}
	run.Text = strings.TrimSpace(strings.Join(texts, "\n"))
	return run, nil
}

// Summarize renders a one-line receipt: the model set, cost, tokens, and the
// number of permission denials.
func Summarize(r Run) string {
	models := "none"
	if len(r.ModelsUsed) > 0 {
		models = strings.Join(r.ModelsUsed, ",")
	}
	return fmt.Sprintf(
		"models=%s cost=$%.4f tokens=%d (in=%d out=%d) denials=%d",
		models, r.CostUSD, r.TotalTokens, r.InputTokens, r.OutputTokens, len(r.Denials))
}

func parseEventLine(raw string, run *Run, texts *[]string) {
	if raw == "" {
		return
	}
	var event map[string]any
	if err := json.Unmarshal([]byte(raw), &event); err != nil {
		return
	}
	if event == nil {
		return
	}
	part := asObject(event["part"])
	eventType := firstString(event, "type")
	if eventType == "" {
		eventType = firstString(part, "type")
	}
	collectModel(event, part, run)
	switch eventType {
	case "text":
		if text, ok := part["text"].(string); ok {
			if trimmed := strings.TrimSpace(text); trimmed != "" {
				*texts = append(*texts, trimmed)
			}
		}
	case "step_finish", "step-finish":
		addStepFinish(part, run)
	case "tool", "tool_use":
		parseToolEvent(event, part, run)
	}
}

func addStepFinish(part map[string]any, run *Run) {
	run.CostUSD += asFloat(part["cost"])
	tokens := asObject(part["tokens"])
	if tokens == nil {
		return
	}
	run.InputTokens += asInt(tokens["input"])
	run.OutputTokens += asInt(tokens["output"])
	run.TotalTokens += asInt(tokens["total"])
}

func parseToolEvent(event, part map[string]any, run *Run) {
	name := firstString(part, "tool", "name")
	if name == "" {
		name = firstString(event, "tool", "name")
	}
	state := asObject(part["state"])
	if state == nil {
		state = asObject(event["state"])
	}
	status := ""
	if state != nil {
		status = firstString(state, "status", "state")
	}
	if status == "" {
		status = firstString(part, "status", "state")
	}
	if status == "" {
		status = firstString(event, "status")
	}
	switch normalizeStatus(status) {
	case "completed":
		run.Tools = appendUnique(run.Tools, name)
	default:
		if !denialMarkers[normalizeStatus(status)] {
			return
		}
		message := ""
		for _, source := range []map[string]any{state, part, event} {
			if source == nil {
				continue
			}
			if found := firstString(source, "message", "error", "reason", "detail"); found != "" {
				message = found
				break
			}
		}
		if message == "" {
			message = strings.TrimSpace(status)
		}
		run.Denials = append(run.Denials, Denial{Tool: name, Message: message})
	}
}

func collectModel(event, part map[string]any, run *Run) {
	for _, source := range []map[string]any{part, event} {
		if identifier := modelIdentifier(source); identifier != "" {
			run.ModelsUsed = appendUnique(run.ModelsUsed, identifier)
		}
	}
}

func modelIdentifier(source map[string]any) string {
	if source == nil {
		return ""
	}
	model := firstString(source, "model", "modelID", "model_id")
	if model == "" {
		return ""
	}
	provider := firstString(source, "providerID", "provider_id", "provider")
	if provider != "" && !strings.Contains(model, "/") {
		return provider + "/" + model
	}
	return model
}

func normalizeStatus(status string) string {
	folded := strings.ToLower(strings.TrimSpace(status))
	return strings.NewReplacer("-", "_", " ", "_").Replace(folded)
}

func appendUnique(values []string, value string) []string {
	if value == "" {
		return values
	}
	for _, existing := range values {
		if existing == value {
			return values
		}
	}
	return append(values, value)
}

func firstString(source map[string]any, keys ...string) string {
	if source == nil {
		return ""
	}
	for _, key := range keys {
		if value, ok := source[key].(string); ok {
			if trimmed := strings.TrimSpace(value); trimmed != "" {
				return trimmed
			}
		}
	}
	return ""
}

func asObject(value any) map[string]any {
	object, _ := value.(map[string]any)
	return object
}

func asFloat(value any) float64 {
	switch number := value.(type) {
	case float64:
		return number
	case float32:
		return float64(number)
	case int:
		return float64(number)
	case int64:
		return float64(number)
	case json.Number:
		parsed, err := number.Float64()
		if err == nil {
			return parsed
		}
	case string:
		parsed, err := strconv.ParseFloat(strings.TrimSpace(number), 64)
		if err == nil {
			return parsed
		}
	}
	return 0
}

func asInt(value any) int {
	switch number := value.(type) {
	case float64:
		return int(number)
	case float32:
		return int(number)
	case int:
		return number
	case int64:
		return int(number)
	case json.Number:
		parsed, err := number.Int64()
		if err == nil {
			return int(parsed)
		}
	case string:
		parsed, err := strconv.Atoi(strings.TrimSpace(number))
		if err == nil {
			return parsed
		}
	}
	return 0
}
