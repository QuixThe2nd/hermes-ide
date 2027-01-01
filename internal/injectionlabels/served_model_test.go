package injectionlabels

import (
	"encoding/json"
	"fmt"
	"math/rand/v2"
	"os"
	"testing"
)

// servedStep is one step of testdata/served_model_scenarios.json, which the
// real emitter and capture code replay too
// (tests/agent/test_llm_call_progress.py). Send is [model, base URL,
// provider, attempt].
type servedStep struct {
	Send       []any   `json:"send"`
	Served     string  `json:"served"`
	Call       int     `json:"call"`
	Deployment bool    `json:"deployment"`
	Line       *string `json:"line"`
}

func TestServedModelScenarios(t *testing.T) {
	raw, err := os.ReadFile("testdata/served_model_scenarios.json")
	if err != nil {
		t.Fatal(err)
	}
	var table struct {
		Scenarios []struct {
			Name  string       `json:"name"`
			Steps []servedStep `json:"steps"`
		} `json:"scenarios"`
	}
	if err := json.Unmarshal(raw, &table); err != nil {
		t.Fatal(err)
	}
	if len(table.Scenarios) == 0 {
		t.Fatal("shared table has no scenarios")
	}
	for _, sc := range table.Scenarios {
		t.Run(sc.Name, func(t *testing.T) {
			var memory ServedModels
			calls := []*LLMCall{nil} // call 0 was never announced
			for i, step := range sc.Steps {
				if step.Send != nil {
					route := Route{step.Send[0].(string), step.Send[1].(string), step.Send[2].(string)}
					call := memory.Announce(route, int(step.Send[3].(float64)))
					calls = append(calls, call)
					if got := call.Heading(); got != *step.Line {
						t.Errorf("step %d: sent %q, want %q", i, got, *step.Line)
					}
					continue
				}
				call := calls[step.Call]
				changed := memory.Served(call, step.Served, step.Deployment)
				if changed != (step.Line != nil) {
					t.Errorf("step %d: %q corrected = %v, want %v", i, step.Served, changed, step.Line != nil)
				} else if changed && call.Heading() != *step.Line {
					t.Errorf("step %d: corrected to %q, want %q", i, call.Heading(), *step.Line)
				}
			}
		})
	}
}

func TestSameModel(t *testing.T) {
	for _, c := range []struct {
		a, b string
		want bool
	}{
		{"gpt-5.2", "gpt-5.2", true},
		{"openai/GPT-5.2", "gpt-5.2", true},
		{"gpt-5.2", "gpt-5.2-2025-12-11", true},
		{"claude-opus-5-6", "anthropic/claude-opus-5-6-20260115", true},
		{"gpt-5.2-2025-12-11", "gpt-5.2-2026-01-20", false}, // a pinned snapshot is its own model
		{"gpt-5.2", "gpt-5.2-mini", false},
		{"gpt-5.2", "gpt-5.2-2025", false},
		{"gpt-5", "gpt-5.2", false},
		{"claude-opus-5-6", "claude-opus-5-5", false},
		{"-20260115", "", false}, // a bare date is not a dated anything
	} {
		if got := SameModel(c.a, c.b); got != c.want {
			t.Errorf("SameModel(%q, %q) = %v, want %v", c.a, c.b, got, c.want)
		}
		if got := SameModel(c.b, c.a); got != c.want {
			t.Errorf("SameModel(%q, %q) = %v, want %v", c.b, c.a, got, c.want)
		}
	}
}

// TestServedNameStaysOnItsRoute: over random traffic on routes that differ in
// exactly one part, with responses arriving late and out of order, a line only
// ever names its own request or a model that served that same route.
func TestServedNameStaysOnItsRoute(t *testing.T) {
	var routes []Route
	for _, model := range []string{"hermes", "hermes-fast"} {
		for _, url := range []string{"http://a.example/v1", "http://b.example/v1"} {
			for _, provider := range []string{"custom", "other"} {
				routes = append(routes, Route{model, url, provider})
			}
		}
	}
	remembered := 0
	for seed := range uint64(200) {
		rng := rand.New(rand.NewPCG(seed, 2))
		var memory ServedModels
		var calls []*LLMCall
		owner := map[string]Route{}
		for range 80 {
			if len(calls) == 0 || rng.IntN(2) == 0 {
				call := memory.Announce(routes[rng.IntN(len(routes))], 1)
				calls = append(calls, call)
				if from, ok := owner[call.Shown]; ok {
					remembered++
					if from != call.Route {
						t.Fatalf("seed %d: %q served %v but is expected on %v", seed, call.Shown, from, call.Route)
					}
				} else if call.Shown != call.Route.Model {
					t.Fatalf("seed %d: %v announced as unknown model %q", seed, call.Route, call.Shown)
				}
				continue
			}
			call := calls[rng.IntN(len(calls))]
			served := fmt.Sprintf("model-%d", len(owner))
			owner[served] = call.Route
			if !memory.Served(call, "vendor/"+served, rng.IntN(2) == 0) || call.Shown != served {
				t.Fatalf("seed %d: %q did not correct the line, shows %q", seed, served, call.Shown)
			}
		}
	}
	if remembered == 0 {
		t.Fatal("no route was ever sent to again after a response")
	}
}

// TestCallIDsAreNeverReused: the display matches a correction to its line by
// id, so two calls must never share one, and 0 stays free for "no call".
func TestCallIDsAreNeverReused(t *testing.T) {
	var memory ServedModels
	seen := map[int]bool{0: true}
	for attempt := range 50 {
		call := memory.Announce(Route{Model: "m"}, attempt)
		if seen[call.ID] {
			t.Fatalf("id %d used twice", call.ID)
		}
		seen[call.ID] = true
	}
}

// ExampleServedModels: a proxy alias is announced by name until a response
// says which model answers it.
func ExampleServedModels() {
	var memory ServedModels
	route := Route{Model: "hermes", BaseURL: "http://proxy.example/v1", Provider: "custom"}
	first := memory.Announce(route, 1)
	fmt.Println(first.Heading())
	memory.Served(first, "anthropic/claude-opus-5-6", true)
	fmt.Println(first.Heading())
	fmt.Println(memory.Announce(route, 2).Heading())
	// Output:
	// 💭 hermes is thinking
	// 💭 claude-opus-5-6 is thinking
	// 💭 claude-opus-5-6 is thinking (attempt 2)
}
