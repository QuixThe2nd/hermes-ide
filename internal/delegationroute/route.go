// Package delegationroute is the Go contract for mapping a requested delegate
// backend onto the route that actually runs. It is the documented twin of
// _resolve_route in tools/delegate_tool.py: same rules, independently tested.
// The Python tree still executes the Python copy; this package is the Go
// contract, the same arrangement as internal/delegationcontrol — it is not
// imported by Python.
package delegationroute

import "strings"

// legacyRouteValues are the stored values understood as the opencode route.
var legacyRouteValues = map[string]bool{
	"claude":      true,
	"claude-code": true,
	"claudecode":  true,
}

// opencodeRoute is the external delegate route.
const opencodeRoute = "opencode"

// Resolve maps a requested delegate backend onto the route that actually runs.
// ok=false means the backend is not a legacy value understood by the opencode
// route and the caller must leave the call untouched (including Model and
// Goal). Resolve never mutates args.
func Resolve(backend string, args map[string]any) (route string, goal string, model string, ok bool) {
	normalized := strings.ToLower(strings.TrimSpace(backend))
	if !legacyRouteValues[normalized] {
		return normalized, stringArg(args, "goal"), stringArg(args, "model"), false
	}

	goal = strings.TrimSpace(stringArg(args, "goal"))
	task := strings.TrimSpace(stringArg(args, "task"))
	if goal == "" {
		goal = task
	}
	if context := strings.TrimSpace(stringArg(args, "context")); context != "" {
		goal = strings.TrimSpace(goal + "\n\nContext:\n" + context)
	}

	model = strings.TrimSpace(stringArg(args, "model"))
	if model != "" && !strings.HasPrefix(model, opencodeRoute+"/") {
		model = ""
	}
	return opencodeRoute, goal, model, true
}

func stringArg(args map[string]any, key string) string {
	if args == nil {
		return ""
	}
	value, _ := args[key].(string)
	return value
}
