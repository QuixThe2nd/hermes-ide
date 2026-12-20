package jevnotices

import (
	"context"
	"fmt"
	"math"
	"net/http"
	"net/http/httptest"
	"testing"
)

// TestSanitizeFrictionResultAcceptsValidVerdicts: every verdict shape the
// contract allows passes through unchanged — Go owns these rules; the Python
// bridge performs only a minimal shape check.
func TestSanitizeFrictionResultAcceptsValidVerdicts(t *testing.T) {
	valid := []FrictionResult{
		// A friction verdict names one papercut category and a severity.
		{Friction: true, Category: "tool", Severity: "minor", Confidence: 0.9},
		{Friction: true, Category: "docs", Severity: "major", Confidence: 0.5},
		{Friction: true, Category: "workflow", Severity: "minor", Confidence: 0},
		{Friction: true, Category: "platform", Severity: "major", Confidence: 1},
		{Friction: true, Category: "missing_capability", Severity: "minor", Confidence: 0.25},
		{Friction: true, Category: "repo", Severity: "major", Confidence: 0.75},
		// A clean verdict carries only the confidence.
		{Friction: false, Confidence: 0.95},
		{Friction: false},
		// A failure verdict carries only the token-shaped error class.
		{Friction: false, Error: "http_500"},
		{Friction: false, Error: "schema_mismatch"},
		{Friction: false, Error: "invalid_bridge_result"},
	}
	for _, verdict := range valid {
		if got := SanitizeFrictionResult(verdict); got != verdict {
			t.Errorf("SanitizeFrictionResult(%+v) = %+v, want unchanged", verdict, got)
		}
	}
}

// TestSanitizeFrictionResultFailsClosedOnViolations: any verdict violating
// the consistency rules becomes the fail-closed invalid_bridge_result
// verdict — friction false, empty fields, token error class.
func TestSanitizeFrictionResultFailsClosedOnViolations(t *testing.T) {
	violations := []struct {
		name    string
		verdict FrictionResult
	}{
		// friction=true without a category can never become a papercut
		{"friction without category", FrictionResult{Friction: true, Severity: "minor", Confidence: 0.9}},
		// a category outside the plugin's set is rejected, not passed through
		{"unknown category", FrictionResult{Friction: true, Category: "everything", Severity: "minor", Confidence: 0.9}},
		// "none" is the classifier-only clean-turn label, never a verdict category
		{"none category", FrictionResult{Friction: true, Category: "none", Severity: "minor", Confidence: 0.9}},
		// a success verdict missing its severity
		{"friction without severity", FrictionResult{Friction: true, Category: "tool", Confidence: 0.9}},
		{"unknown severity", FrictionResult{Friction: true, Category: "tool", Severity: "critical", Confidence: 0.9}},
		// out-of-range or non-finite confidence
		{"confidence above 1", FrictionResult{Friction: true, Category: "tool", Severity: "minor", Confidence: 1.5}},
		{"negative confidence", FrictionResult{Confidence: -0.1}},
		{"NaN confidence", FrictionResult{Confidence: math.NaN()}},
		{"infinite confidence", FrictionResult{Confidence: math.Inf(1)}},
		// error classes carry no detail past the token shape
		{"error with detail", FrictionResult{Error: "http_500 private detail"}},
		{"overlong error", FrictionResult{Error: "this_error_class_is_far_too_long_to_be_a_real_token_x"}},
		// an error verdict excludes every friction field
		{"error with friction", FrictionResult{Friction: true, Category: "tool", Severity: "minor", Error: "http_500"}},
		{"error with category", FrictionResult{Category: "tool", Error: "http_500"}},
		// a clean verdict carries no category or severity
		{"clean with category", FrictionResult{Category: "tool", Confidence: 0.9}},
		{"clean with severity", FrictionResult{Severity: "minor", Confidence: 0.9}},
	}
	for _, test := range violations {
		t.Run(test.name, func(t *testing.T) {
			got := SanitizeFrictionResult(test.verdict)
			want := FrictionResult{Friction: false, Error: "invalid_bridge_result"}
			if got != want {
				t.Fatalf("SanitizeFrictionResult(%+v) = %+v, want %+v", test.verdict, got, want)
			}
		})
	}
}

// TestFrictionDetectResultsAlwaysSatisfyTheContract: every outcome of a real
// DetectFriction run — success, clean turn, and each failure class — already
// satisfies the contract, so the op's sanitize pass is a no-op in practice
// and a guard against construction regressions.
func TestFrictionDetectResultsAlwaysSatisfyTheContract(t *testing.T) {
	bodies := []string{
		`{"answers":{"friction":{"choice":"tool","confidence":0.91},"severity":{"choice":"major"}}}`,
		`{"answers":{"friction":{"choice":"none","confidence":0.97}}}`,
		`{"answers":{"friction":{"choice":"other","confidence":0.9},"severity":{"choice":"minor"}}}`,
		`{`,
	}
	for _, body := range bodies {
		server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			fmt.Fprint(w, body)
		}))
		result := DetectFriction(context.Background(), server.Client(), server.URL, frictionRequest())
		server.Close()
		if !validFrictionResult(result) {
			t.Errorf("body %q: result %+v violates the final verdict contract", body, result)
		}
	}
	// Input-validation failures satisfy the contract too.
	for _, request := range []FrictionRequest{
		{FinalResponse: "r", Credential: "k"},
		{Message: "m", Credential: "k"},
		{Message: "m", FinalResponse: "r"},
	} {
		result := DetectFriction(context.Background(), nil, "", request)
		if !validFrictionResult(result) {
			t.Errorf("request %+v: result %+v violates the final verdict contract", request, result)
		}
	}
}
