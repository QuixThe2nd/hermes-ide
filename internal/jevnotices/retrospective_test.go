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

func retrospectiveRequest() RetrospectiveRequest {
	return RetrospectiveRequest{
		Message:           "why is the proxy down?",
		FinalResponse:     "It is probably a DNS issue.",
		InitialLabel:      "chat",
		InitialConfidence: 0.41,
		Credential:        "scoped-test-key",
	}
}

// The Decisions endpoint rejects vendor-prefixed model names.
func TestJEVModelIsBareName(t *testing.T) {
	if JEVModel == "" || strings.Contains(JEVModel, "/") {
		t.Errorf("JEVModel = %q, want a non-empty name without a vendor prefix", JEVModel)
	}
}

func TestRetrospectiveClassificationSendsExchangeAndInitialDecision(t *testing.T) {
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
		if payload["model"] != JEVModel {
			t.Errorf("model = %#v", payload["model"])
		}
		state, ok := payload["state"].(map[string]any)
		if !ok {
			t.Fatalf("state = %#v", payload["state"])
		}
		for key, want := range map[string]any{
			"message":            "why is the proxy down?",
			"assistant_response": "It is probably a DNS issue.",
			"initial_label":      "chat",
			"initial_confidence": 0.41,
		} {
			if state[key] != want {
				t.Errorf("state[%q] = %#v, want %#v", key, state[key], want)
			}
		}
		questions, ok := payload["questions"].(map[string]any)
		if !ok {
			t.Fatalf("questions = %#v", payload["questions"])
		}
		intent, ok := questions["intent"].(map[string]any)
		if !ok || intent["type"] != "choice" {
			t.Fatalf("intent question = %#v", questions["intent"])
		}
		instructions, _ := intent["instructions"].(string)
		for _, fragment := range []string{"assistant_response", "initial_label", "evidence only"} {
			if !strings.Contains(instructions, fragment) {
				t.Errorf("instructions omit %q", fragment)
			}
		}
		criteria, ok := intent["criteria"].(map[string]any)
		if !ok {
			t.Fatalf("criteria = %#v", intent["criteria"])
		}
		for _, label := range []string{"chat", "task", "approval", "chase"} {
			criterion, ok := criteria[label].(map[string]any)
			if !ok || criterion["what"] == "" {
				t.Errorf("criterion %q = %#v", label, criteria[label])
			}
			if _, forbidden := criterion["options"]; forbidden {
				t.Errorf("criterion %q carries options", label)
			}
		}
		w.Header().Set("Content-Type", "application/json")
		fmt.Fprint(w, `{"answers":{"intent":{"choice":"task","confidence":0.93}}}`)
	}))
	defer server.Close()

	result := ClassifyRetrospective(context.Background(), server.Client(), server.URL, retrospectiveRequest())
	if calls.Load() != 1 {
		t.Fatalf("requests = %d", calls.Load())
	}
	if result.Label != "task" || result.Confidence != 0.93 || result.Error != "" {
		t.Fatalf("result = %+v", result)
	}
	if result.Recover {
		t.Fatal("a high-confidence task after chat must never request recovery")
	}
	if result.Comparison != "changed" {
		t.Fatalf("comparison = %q", result.Comparison)
	}
	if result.Notice != "```\n🔍 Retrospective Intent: Task (0.93)\n```" {
		t.Fatalf("notice = %q", result.Notice)
	}
}

func TestRetrospectiveLabelsAreVisible(t *testing.T) {
	for _, label := range []string{"chat", "task", "approval", "chase"} {
		t.Run(label, func(t *testing.T) {
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
				fmt.Fprintf(w, `{"answers":{"intent":{"choice":%q,"confidence":0.88}}}`, label)
			}))
			defer server.Close()
			request := retrospectiveRequest()
			request.InitialLabel = label
			result := ClassifyRetrospective(context.Background(), server.Client(), server.URL, request)
			if result.Label != label || result.Confidence != 0.88 || result.Error != "" {
				t.Fatalf("result = %+v", result)
			}
			want := "```\n🔍 Retrospective Intent: " + strings.ToUpper(label[:1]) + label[1:] + " (0.88)\n```"
			if result.Notice != want {
				t.Fatalf("notice = %q, want %q", result.Notice, want)
			}
			if result.Comparison != "consistent" {
				t.Fatalf("comparison = %q", result.Comparison)
			}
			if result.Recover {
				t.Fatal("an already-handled initial label recovered again")
			}
		})
	}
}

// TestRetrospectiveRecoverIsNeverRequested pins the JSON contract after the
// recovery arm was removed: every input that the retired policy mapped to
// recover=true — an unhandled chat/unknown arrival followed by a task verdict
// at or above the old 0.6 floor, up to 1.0 — must now report recover=false,
// while the verdict itself (label, confidence, comparison) is still delivered
// so the audit row and the visible notice stay exactly as they were.
func TestRetrospectiveRecoverIsNeverRequested(t *testing.T) {
	tests := []struct {
		name       string
		initial    string
		label      string
		confidence float64
	}{
		{"chat task at old floor", "chat", "task", 0.6},
		{"unknown task at old floor", "unknown", "task", 0.6},
		{"chat task high confidence", "chat", "task", 0.93},
		{"unknown task high confidence", "unknown", "task", 0.95},
		{"chat task at max", "chat", "task", 1},
		{"unknown task at max", "unknown", "task", 1},
		{"chat task below old floor", "chat", "task", 0.59},
		{"handled task", "task", "task", 0.99},
		{"handled approval", "approval", "task", 0.99},
		{"handled chase", "chase", "task", 0.99},
		{"chat chat", "chat", "chat", 0.99},
		{"chat approval", "chat", "approval", 0.99},
		{"chat chase", "chat", "chase", 0.99},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
				fmt.Fprintf(w, `{"answers":{"intent":{"choice":%q,"confidence":%v}}}`, test.label, test.confidence)
			}))
			defer server.Close()
			request := retrospectiveRequest()
			request.InitialLabel = test.initial
			result := ClassifyRetrospective(context.Background(), server.Client(), server.URL, request)
			if result.Label != test.label || result.Confidence != test.confidence || result.Error != "" {
				t.Fatalf("verdict = %+v, want %s/%v", result, test.label, test.confidence)
			}
			if result.Recover {
				t.Fatalf("recover = true for %s -> %s (%v); recovery was removed", test.initial, test.label, test.confidence)
			}
		})
	}
}

// TestRetrospectiveFailuresNeverRequestRecover covers the failure shape: a
// failed verdict is recover=false on every error class, and the field is
// present in the serialized JSON so the Python boundary can keep validating it.
func TestRetrospectiveFailuresNeverRequestRecover(t *testing.T) {
	for _, errorClass := range []string{"empty_message", "missing_credential", "invalid_initial_label", "invalid_transport"} {
		t.Run(errorClass, func(t *testing.T) {
			request := retrospectiveRequest()
			var client *http.Client
			endpoint := "http://decisions.invalid/jev/decisions"
			switch errorClass {
			case "empty_message":
				request.Message = " "
			case "missing_credential":
				request.Credential = ""
			case "invalid_initial_label":
				request.InitialLabel = "bogus"
			case "invalid_transport":
				client, endpoint = nil, ""
			}
			result := ClassifyRetrospective(context.Background(), client, endpoint, request)
			if result.Error != errorClass {
				t.Fatalf("error = %q, want %q", result.Error, errorClass)
			}
			encoded, err := json.Marshal(result)
			if err != nil {
				t.Fatalf("marshal: %v", err)
			}
			if !strings.Contains(string(encoded), `"recover":false`) {
				t.Fatalf("serialized result omits recover=false: %s", encoded)
			}
		})
	}
}

func TestRetrospectiveFailuresRetryOnceAndFailClosed(t *testing.T) {
	tests := []struct {
		name      string
		status    int
		body      string
		wantError string
	}{
		{"HTTP", http.StatusInternalServerError, `{}`, "http_500"},
		{"invalid choice", http.StatusOK, `{"answers":{"intent":{"choice":"other","confidence":0.9}}}`, "schema_mismatch"},
		{"invalid confidence", http.StatusOK, `{"answers":{"intent":{"choice":"task","confidence":1.5}}}`, "schema_mismatch"},
		{"missing answer", http.StatusOK, `{"answers":{}}`, "schema_mismatch"},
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
			result := ClassifyRetrospective(context.Background(), server.Client(), server.URL, retrospectiveRequest())
			if calls.Load() != 2 {
				t.Fatalf("requests = %d, want 2", calls.Load())
			}
			if result.Label != "unknown" || result.Confidence != 0 || result.Recover || result.Error != test.wantError {
				t.Fatalf("result = %+v", result)
			}
			if result.Notice != "```\n🔍 Retrospective Intent: failed ("+test.wantError+")\n```" {
				t.Fatalf("notice = %q", result.Notice)
			}
		})
	}
}

func TestRetrospectiveInvalidInputMakesNoRequest(t *testing.T) {
	var calls atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		calls.Add(1)
		fmt.Fprint(w, `{"answers":{"intent":{"choice":"task","confidence":0.9}}}`)
	}))
	defer server.Close()
	tests := []struct {
		name   string
		mutate func(*RetrospectiveRequest)
	}{
		{"empty message", func(r *RetrospectiveRequest) { r.Message = " " }},
		{"empty response", func(r *RetrospectiveRequest) { r.FinalResponse = " " }},
		{"missing credential", func(r *RetrospectiveRequest) { r.Credential = "" }},
		{"unknown initial label", func(r *RetrospectiveRequest) { r.InitialLabel = "bogus" }},
		{"invalid initial confidence", func(r *RetrospectiveRequest) { r.InitialConfidence = 2 }},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			request := retrospectiveRequest()
			test.mutate(&request)
			result := ClassifyRetrospective(context.Background(), server.Client(), server.URL, request)
			if result.Label != "unknown" || result.Recover || result.Error == "" {
				t.Fatalf("result = %+v", result)
			}
		})
	}
	if calls.Load() != 0 {
		t.Fatalf("invalid inputs made %d requests", calls.Load())
	}
}
