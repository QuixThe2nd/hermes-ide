// Package claudetimeout is the Go contract for the Claude Code delegation
// wall-clock clamp, mirroring _clamp_timeout_seconds in
// tools/agent_cli_runner.py and its delegate_claude_agent partial in
// tools/claude_agent_tool.py. The Python tree still executes the Python
// copy; this package is the Go contract, the same arrangement as
// internal/claudetransport — it is not imported by Python.
//
// Claude Code delegations have no ceiling: MAX_TIMEOUT_SECONDS is 0, so a
// positive caller timeout past the 60-second minimum is honored as given
// (the removed one-hour cap must never come back), and 0, negative, or
// invalid values stay unlimited.
package claudetimeout

import (
	"strconv"
	"strings"
)

// Agent bounds mirrored from tools/claude_agent_tool.py: no default
// wall-clock limit, a 60-second floor on explicit limits, and no ceiling
// (0 disables the cap in the Python clamp).
const (
	defaultTimeoutSeconds = 0
	minTimeoutSeconds     = 60
	maxTimeoutSeconds     = 0
)

// Clamp mirrors tools.agent_cli_runner._clamp_timeout_seconds bound with
// delegate_claude_agent's own bounds. raw is the caller-supplied value as
// the model sends it (the Python signature takes an int but coerces
// whatever arrives); an empty or non-integer raw is the default.
func Clamp(raw string) int {
	return clamp(raw, defaultTimeoutSeconds, minTimeoutSeconds, maxTimeoutSeconds)
}

// clamp mirrors the shared Python helper: invalid input becomes the
// default, anything <= 0 is unlimited (no wall-clock limit and no stall
// kill), and a positive maximum caps positive values after the minimum is
// applied. maximum <= 0 means the agent has no ceiling.
func clamp(raw string, defaultValue, minimum, maximum int) int {
	value, err := strconv.Atoi(strings.TrimSpace(raw))
	if err != nil {
		value = defaultValue
	}
	if value <= 0 {
		return 0
	}
	if maximum > 0 && value > maximum {
		value = maximum
	}
	if value < minimum {
		return minimum
	}
	return value
}
