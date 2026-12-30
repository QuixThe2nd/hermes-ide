package jevnotices

import (
	"context"
	"encoding/json"
	"fmt"
	"math"
	"net/http"
	"net/http/httptest"
	"testing"
)

func TestAskDecisionsRetriesOnceAndKeepsTheLastFailure(t *testing.T) {
	good, bad := `{"answers":{"q":{"v":7}}}`, `{"answers":{}}`
	tests := []struct {
		name        string
		replies     []string // "" replies 503
		wantValue   int
		wantFailure string
		wantCalls   int
	}{
		{"first attempt", []string{good, good}, 7, "", 1},
		{"retry after an HTTP failure", []string{"", good}, 7, "", 2},
		{"retry after rejected answers", []string{bad, good}, 7, "", 2},
		{"last failure is HTTP", []string{bad, ""}, 0, "http_503", 2},
		{"last failure is the decoder's", []string{"", bad}, 0, "schema_mismatch", 2},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			calls := 0
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				reply := test.replies[calls]
				calls++
				if got := r.Header.Get("Authorization"); got != "Bearer k" {
					t.Errorf("Authorization = %q", got)
				}
				if reply == "" {
					w.WriteHeader(http.StatusServiceUnavailable)
				}
				fmt.Fprint(w, reply)
			}))
			defer server.Close()
			value, failure := askDecisions(context.Background(), server.Client(), server.URL, "k",
				map[string]any{"s": 1}, map[string]any{"q": 2},
				func(answers map[string]json.RawMessage) (int, string) {
					var answer struct{ V int }
					if json.Unmarshal(answers["q"], &answer) != nil {
						return 99, "schema_mismatch"
					}
					return answer.V, ""
				})
			if value != test.wantValue || failure != test.wantFailure || calls != test.wantCalls {
				t.Fatalf("got (%d, %q) after %d calls, want (%d, %q) after %d",
					value, failure, calls, test.wantValue, test.wantFailure, test.wantCalls)
			}
		})
	}
}

func TestProbabilityAcceptsOnlyNumbersInRange(t *testing.T) {
	for _, value := range []any{0.0, 0.5, 1.0} {
		if got, ok := probability(value); !ok || got != value {
			t.Errorf("probability(%v) = %v, %v", value, got, ok)
		}
	}
	for _, value := range []any{nil, "0.5", true, 1, -0.01, 1.01, math.NaN(), math.Inf(1), math.Inf(-1)} {
		if got, ok := probability(value); ok {
			t.Errorf("probability(%v) accepted as %v", value, got)
		}
	}
}
