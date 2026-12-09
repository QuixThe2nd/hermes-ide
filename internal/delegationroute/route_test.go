package delegationroute

import (
	"reflect"
	"testing"
)

func TestResolve(t *testing.T) {
	tests := []struct {
		name      string
		backend   string
		args      map[string]any
		wantRoute string
		wantGoal  string
		wantModel string
		wantOK    bool
	}{
		{
			name:      "legacy value claude",
			backend:   "claude",
			args:      map[string]any{"goal": "do it"},
			wantRoute: "opencode",
			wantGoal:  "do it",
			wantOK:    true,
		},
		{
			name:      "legacy value claude-code",
			backend:   "claude-code",
			args:      map[string]any{},
			wantRoute: "opencode",
			wantOK:    true,
		},
		{
			name:      "legacy value claudecode",
			backend:   "claudecode",
			args:      map[string]any{},
			wantRoute: "opencode",
			wantOK:    true,
		},
		{
			name:      "legacy value is case and space insensitive",
			backend:   "  Claude  ",
			args:      map[string]any{},
			wantRoute: "opencode",
			wantOK:    true,
		},
		{
			name:      "unknown backend leaves values untouched",
			backend:   "subagent",
			args:      map[string]any{"goal": "g", "model": "m", "context": "c"},
			wantRoute: "subagent",
			wantGoal:  "g",
			wantModel: "m",
			wantOK:    false,
		},
		{
			name:      "context folds into existing goal",
			backend:   "claude",
			args:      map[string]any{"goal": "do it", "context": "why it matters"},
			wantRoute: "opencode",
			wantGoal:  "do it\n\nContext:\nwhy it matters",
			wantOK:    true,
		},
		{
			name:      "context folds onto task fallback",
			backend:   "claude",
			args:      map[string]any{"task": "do it", "context": "why it matters"},
			wantRoute: "opencode",
			wantGoal:  "do it\n\nContext:\nwhy it matters",
			wantOK:    true,
		},
		{
			name:      "empty goal falls back to task",
			backend:   "claude",
			args:      map[string]any{"goal": "   ", "task": "from task"},
			wantRoute: "opencode",
			wantGoal:  "from task",
			wantOK:    true,
		},
		{
			name:      "opencode model id is kept",
			backend:   "claude",
			args:      map[string]any{"model": "opencode/deepseek-v4.1-flash-free"},
			wantRoute: "opencode",
			wantModel: "opencode/deepseek-v4.1-flash-free",
			wantOK:    true,
		},
		{
			name:      "non-opencode model id is dropped",
			backend:   "claude",
			args:      map[string]any{"model": "claude-sonnet-4"},
			wantRoute: "opencode",
			wantModel: "",
			wantOK:    true,
		},
		{
			name:      "empty context does not fold",
			backend:   "claude",
			args:      map[string]any{"goal": "do it", "context": "   "},
			wantRoute: "opencode",
			wantGoal:  "do it",
			wantOK:    true,
		},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			route, goal, model, ok := Resolve(tt.backend, tt.args)
			if route != tt.wantRoute {
				t.Errorf("route = %q, want %q", route, tt.wantRoute)
			}
			if goal != tt.wantGoal {
				t.Errorf("goal = %q, want %q", goal, tt.wantGoal)
			}
			if model != tt.wantModel {
				t.Errorf("model = %q, want %q", model, tt.wantModel)
			}
			if ok != tt.wantOK {
				t.Errorf("ok = %v, want %v", ok, tt.wantOK)
			}
		})
	}
}

func TestResolveDoesNotMutateArgs(t *testing.T) {
	args := map[string]any{
		"goal":    "do it",
		"context": "why",
		"model":   "claude-sonnet-4",
	}
	before := map[string]any{}
	for key, value := range args {
		before[key] = value
	}

	Resolve("claude", args)

	if !reflect.DeepEqual(args, before) {
		t.Fatalf("Resolve mutated args: got %#v, want %#v", args, before)
	}
}
