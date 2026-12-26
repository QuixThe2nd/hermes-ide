package modelaccounts

import (
	"context"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

const probeTestKey = "sk-litellm-admin-TESTKEY"

// probeServer stubs the proxy's quota endpoint: it records the request shape
// and answers with the given status/body.
func probeServer(t *testing.T, status int, body string, seen *http.Request) *httptest.Server {
	t.Helper()
	return httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if seen != nil {
			*seen = *r
		}
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(status)
		fmt.Fprint(w, body)
	}))
}

func TestCheckQuotaEndpointOK(t *testing.T) {
	var seen http.Request
	srv := probeServer(t, 200, `{"remaining": 92, "reset_seconds": 3600.5, "route_id": "dep-kimi-1"}`, &seen)
	defer srv.Close()

	// Trailing slash on the base URL must not double the path separator.
	probe := CheckQuotaEndpoint(context.Background(), nil, srv.URL+"/", "dep-kimi-1", probeTestKey)
	if probe.Verdict != ProbeOK {
		t.Fatalf("verdict = %v (%s), want ok", probe.Verdict, probe.Detail)
	}
	if probe.Remaining != 92 || probe.ResetSeconds != 3600.5 {
		t.Fatalf("reading = %d/%v, want 92/3600.5", probe.Remaining, probe.ResetSeconds)
	}
	if seen.Method != http.MethodGet || seen.URL.Path != "/quota/routes/dep-kimi-1" {
		t.Fatalf("request = %s %s, want GET /quota/routes/dep-kimi-1", seen.Method, seen.URL.Path)
	}
	if got := seen.Header.Get("Authorization"); got != "Bearer "+probeTestKey {
		t.Fatalf("Authorization = %q, want Bearer %q", got, probeTestKey)
	}
}

// The window length is optional: a proxy that states it and an older one that
// omits it both satisfy the contract.
func TestCheckQuotaEndpointWindowLength(t *testing.T) {
	cases := []struct {
		name string
		body string
		want float64
	}{
		{"stated", `{"remaining": 92, "reset_seconds": 3600, "window_seconds": 604800}`, 604800},
		{"older proxy", `{"remaining": 92, "reset_seconds": 3600}`, 0},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			srv := probeServer(t, 200, tc.body, nil)
			defer srv.Close()
			probe := CheckQuotaEndpoint(context.Background(), srv.Client(), srv.URL, "dep-kimi-1", probeTestKey)
			if probe.Verdict != ProbeOK || probe.WindowSeconds != tc.want {
				t.Fatalf("probe = %v window %v (%s), want ok window %v", probe.Verdict, probe.WindowSeconds, probe.Detail, tc.want)
			}
		})
	}
}

func TestCheckQuotaEndpointVerdicts(t *testing.T) {
	// The 422 row carries the exact body FastAPI 0.136 produced in the live
	// regression: every request to the mounted endpoint answered with it.
	fastapi422 := `{"detail":[{"type":"missing","loc":["query","request"],"msg":"Field required","input":null}]}`
	cases := []struct {
		name   string
		status int
		body   string
		want   ProbeVerdict
	}{
		{"auth rejected 401", 401, `{"error":"unauthorized"}`, ProbeAuthRejected},
		{"auth rejected 403", 403, `{"error":"unauthorized"}`, ProbeAuthRejected},
		{"unknown route", 404, `{"error":"unknown route"}`, ProbeUnknownRoute},
		{"wiring broken 422", 422, fastapi422, ProbeWiringBroken},
		{"wiring broken 405", 405, `{"detail":"Method Not Allowed"}`, ProbeWiringBroken},
		{"bad payload json", 200, `not json`, ProbeBadPayload},
		{"bad payload missing fields", 200, `{"remaining": 92}`, ProbeBadPayload},
		{"bad payload route echo", 200, `{"remaining": 92, "reset_seconds": 1, "route_id": "other"}`, ProbeBadPayload},
		{"unexpected status", 500, `{"error":"boom"}`, ProbeTransportError},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			srv := probeServer(t, tc.status, tc.body, nil)
			defer srv.Close()
			probe := CheckQuotaEndpoint(context.Background(), srv.Client(), srv.URL, "dep-kimi-1", probeTestKey)
			if probe.Verdict != tc.want {
				t.Fatalf("verdict = %v (%s), want %v", probe.Verdict, probe.Detail, tc.want)
			}
			if strings.Contains(probe.Detail, probeTestKey) {
				t.Fatalf("detail leaks the admin key: %q", probe.Detail)
			}
		})
	}
}

func TestCheckQuotaEndpointTransportError(t *testing.T) {
	srv := probeServer(t, 200, `{}`, nil)
	url := srv.URL
	srv.Close()
	probe := CheckQuotaEndpoint(context.Background(), srv.Client(), url, "dep-kimi-1", probeTestKey)
	if probe.Verdict != ProbeTransportError {
		t.Fatalf("verdict = %v, want transport-error", probe.Verdict)
	}
	if strings.Contains(probe.Detail, probeTestKey) {
		t.Fatalf("detail leaks the admin key: %q", probe.Detail)
	}
}
