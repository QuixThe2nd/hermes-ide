package spillbudget

import (
	"reflect"
	"testing"
)

// The default budget must match the historical hardcoded Python
// behavior exactly: a config without the tool_budget keys is
// byte-identical to the pre-config behavior.
func TestDefaultBudgetMatchesHistoricalConstants(t *testing.T) {
	b := DefaultBudget()
	if b.DefaultResultSize != DefaultResultSizeChars {
		t.Fatalf("DefaultResultSize = %d, want %d", b.DefaultResultSize, DefaultResultSizeChars)
	}
	if b.TurnBudget != DefaultTurnBudgetChars {
		t.Fatalf("TurnBudget = %d, want %d", b.TurnBudget, DefaultTurnBudgetChars)
	}
	if b.PreviewSize != DefaultPreviewSizeChars {
		t.Fatalf("PreviewSize = %d, want %d", b.PreviewSize, DefaultPreviewSizeChars)
	}
	if b.MCPResultSize != DefaultMCPResultSizeChars {
		t.Fatalf("MCPResultSize = %d, want %d", b.MCPResultSize, DefaultMCPResultSizeChars)
	}
}

// Pinned tools are never spilled. read_file prevents
// persist->read->persist loops; skill_view keeps instructional content
// inline and complete.
func TestPinnedToolsNeverSpill(t *testing.T) {
	for _, name := range []string{"read_file", "skill_view"} {
		if !IsPinned(name) {
			t.Fatalf("%s must be pinned", name)
		}
		b := Budget{DefaultResultSize: 1_000, ToolOverrides: map[string]int{name: 1}}
		if got := b.ResolveThreshold(name, 100_000); got != Inf {
			t.Fatalf("ResolveThreshold(%q) = %d, want Inf (overrides and caps must not apply)", name, got)
		}
	}
}

// Unpinned tools are never accidentally pinned (e.g. by prefix).
func TestUnpinnedTools(t *testing.T) {
	for _, name := range []string{"terminal", "web_search", "mcp_firecrawl", "read_files", "skill_views"} {
		if IsPinned(name) {
			t.Fatalf("%s must not be pinned", name)
		}
	}
}

func TestResolveThresholdPriority(t *testing.T) {
	b := Budget{
		DefaultResultSize: DefaultResultSizeChars,
		MCPResultSize:     DefaultMCPResultSizeChars,
		ToolOverrides:     map[string]int{"special": 42},
	}
	// tool_overrides beat everything except pins.
	if got := b.ResolveThreshold("special", 100_000); got != 42 {
		t.Fatalf("override = %d, want 42", got)
	}
	// mcp_ prefix gets the MCP value.
	if got := b.ResolveThreshold("mcp_composio_search", 0); got != DefaultMCPResultSizeChars {
		t.Fatalf("mcp = %d, want %d", got, DefaultMCPResultSizeChars)
	}
	// Registry value wins over the default.
	if got := b.ResolveThreshold("moa", 60_000); got != 60_000 {
		t.Fatalf("registry = %d, want 60000", got)
	}
	// No registry value -> default.
	if got := b.ResolveThreshold("web_search", 0); got != DefaultResultSizeChars {
		t.Fatalf("default = %d, want %d", got, DefaultResultSizeChars)
	}
}

// Registry and MCP values are capped by the effective default so a
// scaled-down or operator-lowered budget still constrains them.
func TestResolveThresholdCappedByDefault(t *testing.T) {
	b := Budget{DefaultResultSize: 30_000, MCPResultSize: 50_000}
	if got := b.ResolveThreshold("mcp_anything", 0); got != 30_000 {
		t.Fatalf("mcp capped = %d, want 30000", got)
	}
	if got := b.ResolveThreshold("terminal", 100_000); got != 30_000 {
		t.Fatalf("registry capped = %d, want 30000", got)
	}
}

// Missing or non-positive config values resolve to the built-in
// defaults; positive values are honored.
func TestConfigFallback(t *testing.T) {
	b := BudgetForContextWindow(0, Config{})
	want := DefaultBudget()
	if !reflect.DeepEqual(b, want) {
		t.Fatalf("zero config = %+v, want %+v", b, want)
	}
	b = BudgetForContextWindow(0, Config{ResultSizeChars: -5, PreviewChars: -1, MCPResultSizeChars: 0})
	if !reflect.DeepEqual(b, want) {
		t.Fatalf("invalid config = %+v, want defaults %+v", b, want)
	}
	b = BudgetForContextWindow(0, Config{ResultSizeChars: 30_000, PreviewChars: 200, MCPResultSizeChars: 10_000})
	if b.DefaultResultSize != 30_000 || b.PreviewSize != 200 || b.MCPResultSize != 10_000 {
		t.Fatalf("configured values not honored: %+v", b)
	}
	// Unmentioned knobs keep their defaults.
	if b.TurnBudget != DefaultTurnBudgetChars {
		t.Fatalf("TurnBudget = %d, want %d", b.TurnBudget, DefaultTurnBudgetChars)
	}
}

// The smaller of the configured threshold and the context-scaled value
// wins; the floor still applies to tiny models.
func TestContextScalingSmallerWins(t *testing.T) {
	// Small model: the context-scaled value (16_384*4*0.15 = 9_830,
	// above the 8_000 floor) beats the configured 30K.
	b := BudgetForContextWindow(16_384, Config{ResultSizeChars: 30_000})
	if b.DefaultResultSize >= 30_000 {
		t.Fatalf("scaled size %d must be below the configured cap", b.DefaultResultSize)
	}
	if b.DefaultResultSize < MinResultSizeChars {
		t.Fatalf("scaled size %d below the floor %d", b.DefaultResultSize, MinResultSizeChars)
	}
	// Large model: the configured threshold is the cap.
	b = BudgetForContextWindow(200_000, Config{ResultSizeChars: 30_000})
	if b.DefaultResultSize != 30_000 {
		t.Fatalf("large-model size = %d, want configured 30000", b.DefaultResultSize)
	}
	// Tiny model: the floor guarantees a usable budget.
	b = BudgetForContextWindow(1_000, Config{})
	if b.DefaultResultSize != MinResultSizeChars {
		t.Fatalf("tiny-model size = %d, want floor %d", b.DefaultResultSize, MinResultSizeChars)
	}
	if b.TurnBudget != MinTurnBudgetChars {
		t.Fatalf("tiny-model turn budget = %d, want floor %d", b.TurnBudget, MinTurnBudgetChars)
	}
}

// Without scaling, the historical defaults cap the proportional value:
// a 200K+ model gets exactly the historical constants.
func TestLargeModelByteIdentical(t *testing.T) {
	b := BudgetForContextWindow(1_000_000, Config{})
	if b.DefaultResultSize != DefaultResultSizeChars || b.TurnBudget != DefaultTurnBudgetChars {
		t.Fatalf("huge model = %+v, want historical defaults", b)
	}
}
