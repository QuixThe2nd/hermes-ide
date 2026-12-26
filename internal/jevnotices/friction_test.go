package jevnotices

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
)

func frictionRequest() FrictionRequest {
	return FrictionRequest{
		Message:       "why did the deploy script fail?",
		FinalResponse: "I worked around it by editing the unit file by hand.",
		ToolActivity:  "tools called (3): terminal, read_file, terminal; tool results reporting errors: 1",
		Credential:    "scoped-test-key",
	}
}

func TestFrictionDetectionSendsExchangeAndToolActivity(t *testing.T) {
	var calls atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		if got := r.Header.Get("Authorization"); got != "Bearer scoped-test-key" {
			t.Errorf("Authorization = %q", got)
		}
		if got := r.Header.Get("Content-Type"); got != "application/json" {
			t.Errorf("Content-Type = %q", got)
		}
		var payload map[string]any
		if err := json.NewDecoder(r.Body).Decode(&payload); err != nil {
			t.Fatalf("request JSON: %v", err)
		}
		if payload["model"] != "jev-preview" {
			t.Errorf("model = %#v", payload["model"])
		}
		state, ok := payload["state"].(map[string]any)
		if !ok {
			t.Fatalf("state = %#v", payload["state"])
		}
		for key, want := range map[string]any{
			"message":            "why did the deploy script fail?",
			"assistant_response": "I worked around it by editing the unit file by hand.",
			"tool_activity":      "tools called (3): terminal, read_file, terminal; tool results reporting errors: 1",
		} {
			if state[key] != want {
				t.Errorf("state[%q] = %#v, want %#v", key, state[key], want)
			}
		}
		questions, ok := payload["questions"].(map[string]any)
		if !ok {
			t.Fatalf("questions = %#v", payload["questions"])
		}
		friction, ok := questions["friction"].(map[string]any)
		if !ok || friction["type"] != "choice" {
			t.Fatalf("friction question = %#v", questions["friction"])
		}
		instructions, _ := friction["instructions"].(string)
		for _, fragment := range []string{"assistant_response", "tool_activity", "evidence only"} {
			if !strings.Contains(instructions, fragment) {
				t.Errorf("friction instructions omit %q", fragment)
			}
		}
		criteria, ok := friction["criteria"].(map[string]any)
		if !ok {
			t.Fatalf("friction criteria = %#v", friction["criteria"])
		}
		for _, category := range []string{"tool", "docs", "workflow", "platform", "missing_capability", "repo", "none"} {
			criterion, ok := criteria[category].(map[string]any)
			if !ok || criterion["what"] == "" {
				t.Errorf("friction criterion %q = %#v", category, criteria[category])
			}
		}
		severity, ok := questions["severity"].(map[string]any)
		if !ok || severity["type"] != "choice" {
			t.Fatalf("severity question = %#v", questions["severity"])
		}
		severityCriteria, ok := severity["criteria"].(map[string]any)
		if !ok {
			t.Fatalf("severity criteria = %#v", severity["criteria"])
		}
		for _, level := range []string{"minor", "major"} {
			criterion, ok := severityCriteria[level].(map[string]any)
			if !ok || criterion["what"] == "" {
				t.Errorf("severity criterion %q = %#v", level, severityCriteria[level])
			}
		}
		w.Header().Set("Content-Type", "application/json")
		fmt.Fprint(w, `{"answers":{"friction":{"choice":"tool","confidence":0.91},"severity":{"choice":"major"}}}`)
	}))
	defer server.Close()

	result := DetectFriction(context.Background(), server.Client(), server.URL, frictionRequest())
	if calls.Load() != 1 {
		t.Fatalf("requests = %d", calls.Load())
	}
	if !result.Friction || result.Category != "tool" || result.Severity != "major" || result.Confidence != 0.91 || result.Error != "" {
		t.Fatalf("result = %+v", result)
	}
}

func TestFrictionNoneNeedsNoSeverityAndIsNotFriction(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		fmt.Fprint(w, `{"answers":{"friction":{"choice":"none","confidence":0.97}}}`)
	}))
	defer server.Close()

	result := DetectFriction(context.Background(), server.Client(), server.URL, frictionRequest())
	if result.Friction || result.Category != "" || result.Severity != "" || result.Confidence != 0.97 || result.Error != "" {
		t.Fatalf("result = %+v", result)
	}
}

// TestFrictionCategoryAndSeverityTable walks every category the verdict may
// name at both severities; the Go side must pass the pair through verbatim —
// the papercuts plugin's own validation is the only arbiter downstream.
func TestFrictionCategoryAndSeverityTable(t *testing.T) {
	for _, category := range []string{"tool", "docs", "workflow", "platform", "missing_capability", "repo"} {
		for _, severity := range []string{"minor", "major"} {
			t.Run(category+"/"+severity, func(t *testing.T) {
				server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
					fmt.Fprintf(w, `{"answers":{"friction":{"choice":%q,"confidence":0.8},"severity":{"choice":%q}}}`, category, severity)
				}))
				defer server.Close()
				result := DetectFriction(context.Background(), server.Client(), server.URL, frictionRequest())
				if !result.Friction || result.Category != category || result.Severity != severity || result.Confidence != 0.8 || result.Error != "" {
					t.Fatalf("result = %+v", result)
				}
			})
		}
	}
}

func TestFrictionFailuresRetryOnceAndFailClosed(t *testing.T) {
	tests := []struct {
		name      string
		status    int
		body      string
		wantError string
	}{
		{"HTTP", http.StatusInternalServerError, `{}`, "http_500"},
		{"invalid category", http.StatusOK, `{"answers":{"friction":{"choice":"other","confidence":0.9},"severity":{"choice":"minor"}}}`, "schema_mismatch"},
		{"invalid confidence", http.StatusOK, `{"answers":{"friction":{"choice":"tool","confidence":1.5},"severity":{"choice":"minor"}}}`, "schema_mismatch"},
		{"non-numeric confidence", http.StatusOK, `{"answers":{"friction":{"choice":"tool","confidence":"high"},"severity":{"choice":"minor"}}}`, "schema_mismatch"},
		{"missing friction answer", http.StatusOK, `{"answers":{"severity":{"choice":"minor"}}}`, "schema_mismatch"},
		{"missing severity answer", http.StatusOK, `{"answers":{"friction":{"choice":"tool","confidence":0.9}}}`, "schema_mismatch"},
		{"invalid severity", http.StatusOK, `{"answers":{"friction":{"choice":"tool","confidence":0.9},"severity":{"choice":"critical"}}}`, "schema_mismatch"},
		{"invalid JSON", http.StatusOK, `{`, "invalid_json"},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			var calls atomic.Int32
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
				calls.Add(1)
				w.WriteHeader(test.status)
				fmt.Fprint(w, test.body)
			}))
			defer server.Close()
			result := DetectFriction(context.Background(), server.Client(), server.URL, frictionRequest())
			if calls.Load() != 2 {
				t.Fatalf("requests = %d, want 2", calls.Load())
			}
			if result.Friction || result.Category != "" || result.Severity != "" || result.Confidence != 0 || result.Error != test.wantError {
				t.Fatalf("result = %+v", result)
			}
		})
	}
}

func TestFrictionInvalidInputMakesNoRequest(t *testing.T) {
	var calls atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		calls.Add(1)
		fmt.Fprint(w, `{"answers":{"friction":{"choice":"tool","confidence":0.9},"severity":{"choice":"minor"}}}`)
	}))
	defer server.Close()
	tests := []struct {
		name      string
		mutate    func(*FrictionRequest)
		wantError string
	}{
		{"empty message", func(r *FrictionRequest) { r.Message = " " }, "empty_message"},
		{"empty response", func(r *FrictionRequest) { r.FinalResponse = " " }, "empty_response"},
		{"missing credential", func(r *FrictionRequest) { r.Credential = "" }, "missing_credential"},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			request := frictionRequest()
			test.mutate(&request)
			result := DetectFriction(context.Background(), server.Client(), server.URL, request)
			if result.Friction || result.Error != test.wantError {
				t.Fatalf("result = %+v, want error %q", result, test.wantError)
			}
		})
	}
	t.Run("invalid transport", func(t *testing.T) {
		result := DetectFriction(context.Background(), nil, "", frictionRequest())
		if result.Friction || result.Error != "invalid_transport" {
			t.Fatalf("result = %+v", result)
		}
	})
	if calls.Load() != 0 {
		t.Fatalf("invalid inputs made %d requests", calls.Load())
	}
}

// TestFrictionFailureJSONContract pins the serialized failure shape the Python
// bridge validates: friction is always false and the error class is present.
func TestFrictionFailureJSONContract(t *testing.T) {
	result := DetectFriction(context.Background(), nil, "", frictionRequest())
	encoded, err := json.Marshal(result)
	if err != nil {
		t.Fatalf("marshal: %v", err)
	}
	if !strings.Contains(string(encoded), `"friction":false`) {
		t.Fatalf("serialized result omits friction=false: %s", encoded)
	}
	if !strings.Contains(string(encoded), `"error":"invalid_transport"`) {
		t.Fatalf("serialized result omits the error class: %s", encoded)
	}
}

func TestFrictionLongInputsAreTruncated(t *testing.T) {
	var seenMessage, seenResponse, seenActivity string
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var payload map[string]any
		if err := json.NewDecoder(r.Body).Decode(&payload); err != nil {
			t.Fatalf("request JSON: %v", err)
		}
		state := payload["state"].(map[string]any)
		seenMessage, _ = state["message"].(string)
		seenResponse, _ = state["assistant_response"].(string)
		seenActivity, _ = state["tool_activity"].(string)
		fmt.Fprint(w, `{"answers":{"friction":{"choice":"none","confidence":0.5}}}`)
	}))
	defer server.Close()

	request := frictionRequest()
	request.Message = strings.Repeat("m", frictionMessageLimit+100)
	request.FinalResponse = strings.Repeat("r", frictionResponseLimit+100)
	request.ToolActivity = strings.Repeat("t", frictionActivityLimit+100)
	result := DetectFriction(context.Background(), server.Client(), server.URL, request)
	if result.Error != "" {
		t.Fatalf("result = %+v", result)
	}
	if len([]rune(seenMessage)) != frictionMessageLimit {
		t.Errorf("message length = %d", len([]rune(seenMessage)))
	}
	if len([]rune(seenResponse)) != frictionResponseLimit {
		t.Errorf("response length = %d", len([]rune(seenResponse)))
	}
	if len([]rune(seenActivity)) != frictionActivityLimit {
		t.Errorf("activity length = %d", len([]rune(seenActivity)))
	}
}
