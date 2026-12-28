// Package spillbudget is the Go twin of the tool-result persistence
// budget contract in tools/budget_config.py. Every tool result over the
// per-result threshold is saved to $HERMES_HOME/cache/spillover instead of
// riding every subsequent request in full. Page one stays inline and ends
// with the marker that names the next page (pages.go).
//
// This is the canonical statement of the contract; the Python module is
// what the runtime executes (deployments carry no Go toolchain, the same
// arrangement as every other internal/* twin).
//
// Contract (shared with the Python twin):
//
//   - Defaults: per-result threshold 100_000 chars, per-turn aggregate
//     200_000 chars, inline preview 1_500 chars, MCP per-result
//     threshold 50_000 chars (tools named "mcp_*" routinely return
//     un-paginated 20-50K payloads).
//   - Config keys under "tool_budget:" in config.yaml:
//     result_size_chars, preview_chars, mcp_result_size_chars. Missing,
//     unparseable, or non-positive values fall back to the defaults, so
//     a config without the keys is byte-identical to the historical
//     hardcoded behavior.
//   - Pinned tools (read_file, skill_view) resolve to +Inf and are NEVER
//     saved: read_file is how saved results are read back, so saving a
//     page would only start another (it is shortened instead, FitPage);
//     skill_view returns instructional content the model must read in
//     full, and paging it would let the model stop after page one.
//   - Resolution priority: pinned > per-call tool_overrides > mcp_
//     prefix > registry per-tool value > default. Registry and MCP
//     values are CAPPED by the effective default_result_size so a
//     context-scaled (or operator-lowered) budget still constrains tools
//     registering a fixed 100K max_result_size_chars.
//   - Context scaling: window_chars = context_length * CharsPerToken;
//     default_result_size = max(MinResultSizeChars,
//     min(window_chars*PerResultWindowFraction, configured_result_size))
//     and likewise for the turn budget — the smaller of configured and
//     context-scaled wins, floors guarantee a usable budget for tiny
//     models. A zero/negative/unknown context length keeps the
//     configured (or default) values unscaled.
package spillbudget

import (
	"math"
	"strings"
)

const (
	// DefaultResultSizeChars mirrors
	// tools/budget_config.py::DEFAULT_RESULT_SIZE_CHARS.
	DefaultResultSizeChars = 100_000
	// DefaultTurnBudgetChars mirrors
	// tools/budget_config.py::DEFAULT_TURN_BUDGET_CHARS.
	DefaultTurnBudgetChars = 200_000
	// DefaultPreviewSizeChars mirrors
	// tools/budget_config.py::DEFAULT_PREVIEW_SIZE_CHARS.
	DefaultPreviewSizeChars = 1_500
	// DefaultMCPResultSizeChars mirrors
	// tools/budget_config.py::DEFAULT_MCP_RESULT_SIZE_CHARS.
	DefaultMCPResultSizeChars = 50_000
	// MCPToolPrefix mirrors tools/budget_config.py::MCP_TOOL_PREFIX.
	MCPToolPrefix = "mcp_"

	// MinResultSizeChars mirrors
	// tools/budget_config.py::_MIN_RESULT_SIZE_CHARS: the floor so a
	// tiny model still gets a usable result, never a 0-char budget.
	MinResultSizeChars = 8_000
	// MinTurnBudgetChars mirrors
	// tools/budget_config.py::_MIN_TURN_BUDGET_CHARS.
	MinTurnBudgetChars = 16_000

	// CharsPerToken mirrors agent/model_metadata.py::CHARS_PER_TOKEN,
	// the same rough chars-per-token the estimator uses; a smaller
	// divisor would UNDER-protect small models.
	CharsPerToken = 4

	// PerResultWindowFraction mirrors
	// tools/budget_config.py::_PER_RESULT_WINDOW_FRACTION: the window
	// fraction ONE result may occupy — well under 1.0 since the system
	// prompt, schemas, history and the reply all compete.
	PerResultWindowFraction = 0.15
	// PerTurnWindowFraction mirrors
	// tools/budget_config.py::_PER_TURN_WINDOW_FRACTION.
	PerTurnWindowFraction = 0.30
)

// Inf mirrors the float("inf") pinned-threshold sentinel: the tool is
// never spilled regardless of size.
const Inf = math.MaxInt

// pinnedThresholds mirrors tools/budget_config.py::PINNED_THRESHOLDS.
// Membership means "pinned at infinity"; the map value is never read.
var pinnedThresholds = map[string]struct{}{
	"read_file":  {},
	"skill_view": {},
}

// IsPinned reports whether toolName is pinned (never spilled).
func IsPinned(toolName string) bool {
	_, ok := pinnedThresholds[toolName]
	return ok
}

// Config mirrors the operator-facing "tool_budget:" block in
// config.yaml. The zero value means "key absent" and resolves to the
// built-in defaults.
type Config struct {
	ResultSizeChars    int
	PreviewChars       int
	MCPResultSizeChars int
}

// Budget mirrors tools/budget_config.py::BudgetConfig: the immutable
// per-agent budget constants after config resolution and context
// scaling.
type Budget struct {
	DefaultResultSize int
	TurnBudget        int
	PreviewSize       int
	MCPResultSize     int
	ToolOverrides     map[string]int
}

// DefaultBudget mirrors tools/budget_config.py::DEFAULT_BUDGET — the
// historical hardcoded behavior exactly.
func DefaultBudget() Budget {
	return Budget{
		DefaultResultSize: DefaultResultSizeChars,
		TurnBudget:        DefaultTurnBudgetChars,
		PreviewSize:       DefaultPreviewSizeChars,
		MCPResultSize:     DefaultMCPResultSizeChars,
	}
}

// positiveOrDefault mirrors
// tools/budget_config.py::_positive_int_or_default: a missing,
// unparseable, or non-positive configured value falls back to the
// built-in default. The Python twin receives the raw YAML scalar; this
// Go twin models the already-parsed int, where 0 and negatives are the
// only invalid spellings.
func positiveOrDefault(raw, def int) int {
	if raw <= 0 {
		return def
	}
	return raw
}

// ResolveThreshold mirrors BudgetConfig.resolve_threshold: priority
// pinned > tool_overrides > mcp_ prefix > registry per-tool value >
// default. registryValue is the per-tool max_result_size_chars from the
// tool registry (pass <= 0 when the tool registers none). Registry and
// MCP values are capped by the effective default so a scaled-down or
// operator-lowered budget still constrains them.
func (b Budget) ResolveThreshold(toolName string, registryValue int) int {
	if IsPinned(toolName) {
		return Inf
	}
	if v, ok := b.ToolOverrides[toolName]; ok {
		return v
	}
	if strings.HasPrefix(toolName, MCPToolPrefix) {
		return min(b.MCPResultSize, b.DefaultResultSize)
	}
	if registryValue <= 0 {
		return b.DefaultResultSize
	}
	return min(registryValue, b.DefaultResultSize)
}

// BudgetForContextWindow mirrors
// tools/budget_config.py::budget_for_context_window: scale the budget
// to the model's context window. The proportional value is clamped to
// the configured per-result threshold as a CAP (large models stay
// byte-identical) and floored so a usable preview always survives — the
// smaller of configured and context-scaled wins. A zero/negative
// context length leaves the configured values unscaled.
func BudgetForContextWindow(contextLength int, cfg Config) Budget {
	resultSize := positiveOrDefault(cfg.ResultSizeChars, DefaultResultSizeChars)
	previewSize := positiveOrDefault(cfg.PreviewChars, DefaultPreviewSizeChars)
	mcpResultSize := positiveOrDefault(cfg.MCPResultSizeChars, DefaultMCPResultSizeChars)
	if contextLength <= 0 {
		return Budget{
			DefaultResultSize: resultSize,
			TurnBudget:        DefaultTurnBudgetChars,
			PreviewSize:       previewSize,
			MCPResultSize:     mcpResultSize,
		}
	}
	windowChars := contextLength * CharsPerToken
	return Budget{
		DefaultResultSize: max(MinResultSizeChars,
			min(int(float64(windowChars)*PerResultWindowFraction), resultSize)),
		TurnBudget: max(MinTurnBudgetChars,
			min(int(float64(windowChars)*PerTurnWindowFraction), DefaultTurnBudgetChars)),
		PreviewSize:   previewSize,
		MCPResultSize: mcpResultSize,
	}
}
