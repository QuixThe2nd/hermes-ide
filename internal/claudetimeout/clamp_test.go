package claudetimeout

import (
	"strconv"
	"testing"
)

// TestClamp walks the delegation timeout contract: positive values are
// honored with no ceiling, the 60-second minimum still applies, and 0,
// negative, or invalid input stays unlimited.
func TestClamp(t *testing.T) {
	tests := []struct {
		name string
		raw  string
		want int
	}{
		{name: "above the removed one-hour cap is honored", raw: "3601", want: 3601},
		{name: "two hours passes through", raw: "7200", want: 7200},
		{name: "unbounded positive value passes through", raw: "99999", want: 99999},
		{name: "below the minimum lifts to the minimum", raw: "59", want: minTimeoutSeconds},
		{name: "exact minimum stays", raw: "60", want: minTimeoutSeconds},
		{name: "zero is unlimited", raw: "0", want: 0},
		{name: "negative is unlimited", raw: "-5", want: 0},
		{name: "garbage is unlimited", raw: "garbage", want: defaultTimeoutSeconds},
		{name: "empty is unlimited", raw: "", want: defaultTimeoutSeconds},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			if got := Clamp(tt.raw); got != tt.want {
				t.Errorf("Clamp(%q) = %d, want %d", tt.raw, got, tt.want)
			}
		})
	}
}

// TestClampNoCeiling pins the invariant the one-hour cap removal rests on:
// a zero maximum never pulls a positive value back down.
func TestClampNoCeiling(t *testing.T) {
	for _, raw := range []string{"3600", "3601", "86400"} {
		value, _ := strconv.Atoi(raw)
		if got := clamp(raw, defaultTimeoutSeconds, minTimeoutSeconds, maxTimeoutSeconds); got != value {
			t.Errorf("clamp(%q) = %d, want %d (no ceiling)", raw, got, value)
		}
	}
}

// TestClampAgentBoundsStayToolSpecific mirrors the dedupe contract: the
// clamp keeps the agent's own floor and default, and a capped agent (a
// positive maximum, e.g. a sibling CLI tool) still clamps to its ceiling.
func TestClampAgentBoundsStayToolSpecific(t *testing.T) {
	if got := clamp("1", 0, 60, 0); got != 60 {
		t.Errorf("capped floor: clamp(\"1\") = %d, want 60", got)
	}
	if got := clamp("9999", 0, 60, 1800); got != 1800 {
		t.Errorf("capped agent: clamp(\"9999\", maximum=1800) = %d, want 1800", got)
	}
}
