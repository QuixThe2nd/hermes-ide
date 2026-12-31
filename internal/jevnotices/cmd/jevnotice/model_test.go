package main

import (
	"bytes"
	"encoding/json"
	"io"
	"net/http"
	"strings"
	"testing"

	"github.com/QuixThe2nd/hermes-ide/internal/jevnotices"
)

type roundTripFunc func(*http.Request) (*http.Response, error)

func (f roundTripFunc) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

// TestRunSendsJEVModelOnEveryAttempt drives every classifying operation
// through the production client: the first attempt and the retry must both
// carry the configured model.
func TestRunSendsJEVModelOnEveryAttempt(t *testing.T) {
	tests := []struct {
		name   string
		input  string
		reply  string
		output string
	}{
		{
			name:   "retrospective",
			input:  `{"op":"classify_retrospective","message":"fix the proxy","final_response":"I explained DNS.","initial_label":"chat","initial_confidence":0.4,"credential":"k"}`,
			reply:  `{"answers":{"intent":{"choice":"task","confidence":0.93}}}`,
			output: `"label":"task"`,
		},
		{
			name:   "friction",
			input:  `{"op":"detect_friction","message":"the deploy failed","final_response":"I edited the unit file by hand.","credential":"k"}`,
			reply:  `{"answers":{"friction":{"choice":"tool","confidence":0.91},"severity":{"choice":"major"}}}`,
			output: `"category":"tool"`,
		},
		{
			name:   "goal delivery",
			input:  `{"op":"evaluate_goal_delivery","user_messages":["fix the proxy"],"final_response":"The proxy is fixed.","credential":"k"}`,
			reply:  `{"answers":{"finished":{"type":"noul","noul":0.9},"wait_user":{"type":"noul","noul":0.1},"wait_bg":{"type":"noul","noul":0}}}`,
			output: `"decision":"done","finished":0.9,"wait_user":0.1,"wait_bg":0}`,
		},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			var models []string
			original := http.DefaultTransport
			t.Cleanup(func() { http.DefaultTransport = original })
			http.DefaultTransport = roundTripFunc(func(r *http.Request) (*http.Response, error) {
				if r.URL.String() != jevnotices.JEVDecisionsURL {
					t.Errorf("request URL = %q", r.URL)
				}
				var payload struct {
					Model string `json:"model"`
				}
				if err := json.NewDecoder(r.Body).Decode(&payload); err != nil {
					t.Errorf("request JSON: %v", err)
				}
				models = append(models, payload.Model)
				status := http.StatusOK
				if len(models) == 1 {
					status = http.StatusServiceUnavailable
				}
				return &http.Response{
					StatusCode: status,
					Header:     http.Header{},
					Body:       io.NopCloser(strings.NewReader(test.reply)),
					Request:    r,
				}, nil
			})

			var stdout, stderr bytes.Buffer
			if code := run(strings.NewReader(test.input), &stdout, &stderr); code != 0 {
				t.Fatalf("exit = %d, stderr = %q", code, stderr.String())
			}
			if len(models) != 2 || models[0] != jevnotices.JEVModel || models[1] != jevnotices.JEVModel {
				t.Errorf("models sent = %q, want %q on both attempts", models, jevnotices.JEVModel)
			}
			if !strings.Contains(stdout.String(), test.output) {
				t.Errorf("result = %q, want %s from the retry", stdout.String(), test.output)
			}
		})
	}
}
