package main

import (
	"bytes"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/QuixThe2nd/hermes-ide/internal/modelaccounts"
)

// The bridge contract the Python adapter depends on: JSON request in, JSON
// verdict out, exit 0 — malformed input exits 2 with nothing on stdout.
func TestBridgeRoundTrip(t *testing.T) {
	request := modelaccounts.Inputs{
		Env: map[string]string{"ANTHROPIC_API_KEY": "sk-ant-bridge"},
	}
	raw, err := json.Marshal(request)
	if err != nil {
		t.Fatal(err)
	}
	var stdout, stderr bytes.Buffer
	if code := run(bytes.NewReader(raw), &stdout, &stderr); code != 0 {
		t.Fatalf("exit = %d, stderr = %s", code, stderr.String())
	}
	var verdict modelaccounts.Outputs
	if err := json.Unmarshal(stdout.Bytes(), &verdict); err != nil {
		t.Fatalf("stdout is not the verdict: %v (%q)", err, stdout.String())
	}
	if len(verdict.Accounts) != 1 || verdict.Accounts[0].Provider != "anthropic" {
		t.Fatalf("verdict = %+v", verdict.Accounts)
	}
}

func TestBridgeMalformedInput(t *testing.T) {
	var stdout, stderr bytes.Buffer
	code := run(strings.NewReader("{not json"), &stdout, &stderr)
	if code != 2 {
		t.Fatalf("exit = %d, want 2", code)
	}
	if stdout.Len() != 0 {
		t.Fatalf("malformed input must not emit a verdict, got %q", stdout.String())
	}
}

// No secret material crosses the bridge in either direction: the verdict may
// reference credentials, never carry them.
func TestBridgeVerdictCarriesNoSecrets(t *testing.T) {
	secret := "sk-ant-oatSECRET"
	request := modelaccounts.Inputs{
		AuthStore: map[string]any{
			"credential_pool": map[string]any{
				"anthropic": []any{map[string]any{"id": "c1", "access_token": secret}},
			},
		},
		Env: map[string]string{},
	}
	raw, _ := json.Marshal(request)
	var stdout, stderr bytes.Buffer
	if code := run(bytes.NewReader(raw), &stdout, &stderr); code != 0 {
		t.Fatalf("exit = %d", code)
	}
	if strings.Contains(stdout.String(), secret) {
		t.Fatal("secret leaked into the verdict")
	}
}

// The adapter's env-filter contract: `-print-env-vars` prints the registry
// allowlist as a JSON array and exits 0 without touching stdin.
func TestDispatchPrintEnvVars(t *testing.T) {
	var stdout, stderr bytes.Buffer
	code := dispatch([]string{"-print-env-vars"}, strings.NewReader(""), &stdout, &stderr)
	if code != 0 {
		t.Fatalf("exit = %d, stderr = %s", code, stderr.String())
	}
	var vars []string
	if err := json.Unmarshal(stdout.Bytes(), &vars); err != nil {
		t.Fatalf("stdout is not a JSON array: %v (%q)", err, stdout.String())
	}
	if len(vars) == 0 {
		t.Fatal("allowlist must not be empty")
	}
	// The allowlist mode must never echo bridge material back out.
	if strings.Contains(stdout.String(), "sk-") {
		t.Fatal("allowlist output contains secret-shaped material")
	}
}

// The deploy-probe mode: one authenticated GET against the mounted quota
// endpoint, verdict line on stdout, exit code classifying the outcome. The
// kimi_usage an earlier proxy module still sends changes nothing.
func TestDispatchCheckQuotaEndpoint(t *testing.T) {
	t.Setenv("TEST_LITELLM_ADMIN_KEY", "sk-litellm-admin-TESTKEY")
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		fmt.Fprint(w, `{"remaining": 92, "reset_seconds": 3600, "route_id": "dep-kimi-1", "kimi_usage": {
			"usage": {"resetTime": "2030-01-05T00:00:00Z"}, "limits": [
				{"window": {"duration": 300, "timeUnit": "TIME_UNIT_MINUTE"}, "detail": {"resetTime": "2030-01-05T00:00:00Z"}}]}}`)
	}))
	defer srv.Close()

	var stdout, stderr bytes.Buffer
	code := dispatch([]string{"-check-quota-endpoint", "-base-url", srv.URL,
		"-route-id", "dep-kimi-1", "-key-env", "TEST_LITELLM_ADMIN_KEY"},
		strings.NewReader(""), &stdout, &stderr)
	if code != 0 {
		t.Fatalf("exit = %d, stderr = %s", code, stderr.String())
	}
	if want := "remaining=92 reset_seconds=3600\n"; !strings.HasSuffix(stdout.String(), want) {
		t.Fatalf("stdout = %q, want the quota reading %q", stdout.String(), want)
	}
}

// The live regression shape: FastAPI answered 422 to every request while the
// module reported itself mounted — the probe must fail loudly, exit 5.
func TestDispatchCheckQuotaEndpointWiringBroken(t *testing.T) {
	t.Setenv("TEST_LITELLM_ADMIN_KEY", "sk-litellm-admin-TESTKEY")
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(422)
		fmt.Fprint(w, `{"detail":[{"type":"missing","loc":["query","request"],"msg":"Field required"}]}`)
	}))
	defer srv.Close()

	var stdout, stderr bytes.Buffer
	code := dispatch([]string{"-check-quota-endpoint", "-base-url", srv.URL,
		"-route-id", "dep-kimi-1", "-key-env", "TEST_LITELLM_ADMIN_KEY"},
		strings.NewReader(""), &stdout, &stderr)
	if code != 5 {
		t.Fatalf("exit = %d, want 5 (stderr = %s)", code, stderr.String())
	}
	if !strings.Contains(stderr.String(), "wiring-broken") {
		t.Fatalf("stderr = %q, want the wiring-broken verdict", stderr.String())
	}
	if strings.Contains(stderr.String(), "sk-litellm-admin-TESTKEY") {
		t.Fatal("stderr leaks the admin key")
	}
}

// Missing flags or an unset key variable are usage errors, exit 2, and the
// probe mode never falls through to reading the bridge's stdin.
func TestDispatchCheckQuotaEndpointUsageErrors(t *testing.T) {
	var stdout, stderr bytes.Buffer
	if code := dispatch([]string{"-check-quota-endpoint"}, strings.NewReader(""), &stdout, &stderr); code != 2 {
		t.Fatalf("missing flags: exit = %d, want 2", code)
	}
	if code := dispatch([]string{"-check-quota-endpoint", "-base-url", "http://127.0.0.1:1",
		"-route-id", "dep-kimi-1", "-key-env", "MODELACCOUNTS_TEST_UNSET_KEY"},
		strings.NewReader(""), &stdout, &stderr); code != 2 {
		t.Fatalf("unset key env: exit = %d, want 2", code)
	}
	if stdout.Len() != 0 {
		t.Fatalf("usage errors must not emit a verdict line, got %q", stdout.String())
	}
}

// The adapter's row-label mode: one reset clock with its window in, one label
// out. A malformed request exits 2 so the adapter keeps the plain countdown.
func TestDispatchQuotaLabel(t *testing.T) {
	var stdout, stderr bytes.Buffer
	request := `{"reset_seconds": 7200, "source": "codex", "window": {"limit_window_seconds": 18000}}`
	if code := dispatch([]string{"-quota-label"}, strings.NewReader(request), &stdout, &stderr); code != 0 {
		t.Fatalf("exit = %d, stderr = %s", code, stderr.String())
	}
	var reply struct {
		Label string `json:"label"`
	}
	if err := json.Unmarshal(stdout.Bytes(), &reply); err != nil {
		t.Fatalf("stdout is not JSON: %v", err)
	}
	if reply.Label != "2h/5h" {
		t.Fatalf("label = %q, want 2h/5h", reply.Label)
	}

	stdout.Reset()
	if code := dispatch([]string{"-quota-label"}, strings.NewReader("{nope"), &stdout, &stderr); code != 2 || stdout.Len() != 0 {
		t.Fatalf("malformed request: exit = %d, stdout = %q, want 2 and no label", code, stdout.String())
	}
}

// The adapter's Kimi mode: the raw reply and the clock in, one reading or
// Kimi's error out. Only a malformed request exits 2.
func TestDispatchKimiQuota(t *testing.T) {
	for _, tc := range []struct {
		request string
		code    int
		want    string
	}{
		{`{"body": "{\"usage\": {\"remaining\": 42, \"resetTime\": \"2027-01-01T00:00:00Z\"}}", "now": 1798754400.5}`, 0,
			`{"remaining":42,"reset_seconds":7199.5}` + "\n"},
		{`{"body": "[]", "now": 1798754400.5}`, 0, `{"error":"kimi: invalid usage payload JSON"}` + "\n"},
		{`{nope`, 2, ""},
	} {
		var stdout, stderr bytes.Buffer
		code := dispatch([]string{"-kimi-quota"}, strings.NewReader(tc.request), &stdout, &stderr)
		if code != tc.code || stdout.String() != tc.want {
			t.Errorf("%s: exit = %d, stdout = %q, want %d and %q", tc.request, code, stdout.String(), tc.code, tc.want)
		}
	}
}

// The adapter's reorder mode: rows and guild channels in, the moves out. No
// moves is an empty list, which the adapter tells apart from no reply, and
// Discord's null parent is a channel outside every category.
func TestDispatchWallMoves(t *testing.T) {
	const channels = `"channels": [{"id": "11", "parent_id": "9", "position": 0, "name": "Codex"},
		{"id": "12", "parent_id": "9", "position": 0}, {"id": "9", "parent_id": null, "position": 0}]`
	for _, tc := range []struct {
		request string
		code    int
		want    string
	}{
		{`{"category_id": "9", "rows": [{"id": "11", "rank": -0.5}, {"id": "12", "rank": -1.5}], ` + channels + `}`, 0,
			`{"moves":[{"id":"11","position":1}]}` + "\n"},
		{`{"category_id": "9", "rows": [{"id": "11", "rank": 1}, {"id": "12", "rank": 1}], ` + channels + `}`, 0,
			`{"moves":[]}` + "\n"},
		{`{"category_id": "9", "rows": [{"id": "13", "rank": 1}], ` + channels + `}`, 0,
			`{"error":"expected 1 quota voice channels in guild, found 0"}` + "\n"},
		{`{nope`, 2, ""},
	} {
		var stdout, stderr bytes.Buffer
		code := dispatch([]string{"-wall-moves"}, strings.NewReader(tc.request), &stdout, &stderr)
		if code != tc.code || stdout.String() != tc.want {
			t.Errorf("%s: exit = %d, stdout = %q, want %d and %q", tc.request, code, stdout.String(), tc.code, tc.want)
		}
	}
}

// Any other argv falls through to the bridge.
func TestDispatchFallsThroughToBridge(t *testing.T) {
	raw, _ := json.Marshal(modelaccounts.Inputs{Env: map[string]string{}})
	var stdout, stderr bytes.Buffer
	code := dispatch([]string{"--bogus"}, bytes.NewReader(raw), &stdout, &stderr)
	if code != 0 {
		t.Fatalf("exit = %d, stderr = %s", code, stderr.String())
	}
	var verdict modelaccounts.Outputs
	if err := json.Unmarshal(stdout.Bytes(), &verdict); err != nil {
		t.Fatalf("stdout is not the verdict: %v", err)
	}
}

// The Python adapter settles equal ranks by display_order; the bridge must
// emit it over the wire.
func TestBridgeVerdictEmitsDisplayOrder(t *testing.T) {
	request := modelaccounts.Inputs{
		AuthStore: map[string]any{
			"credential_pool": map[string]any{
				"anthropic": []any{
					map[string]any{"id": "c1", "access_token": "sk-ant-one"},
					map[string]any{"id": "c2", "access_token": "sk-ant-two"},
				},
			},
		},
		Env: map[string]string{},
	}
	raw, err := json.Marshal(request)
	if err != nil {
		t.Fatal(err)
	}
	var stdout, stderr bytes.Buffer
	if code := run(bytes.NewReader(raw), &stdout, &stderr); code != 0 {
		t.Fatalf("exit = %d, stderr = %s", code, stderr.String())
	}
	var verdict struct {
		Accounts     []modelaccounts.Account `json:"accounts"`
		DisplayOrder []string                `json:"display_order"`
	}
	if err := json.Unmarshal(stdout.Bytes(), &verdict); err != nil {
		t.Fatalf("stdout is not the verdict: %v", err)
	}
	if len(verdict.DisplayOrder) != len(verdict.Accounts) || len(verdict.DisplayOrder) == 0 {
		t.Fatalf("display_order must cover every rendered row, got %v (accounts %+v)",
			verdict.DisplayOrder, verdict.Accounts)
	}
	keys := map[string]bool{}
	for _, acct := range verdict.Accounts {
		keys[acct.Key] = true
	}
	for _, key := range verdict.DisplayOrder {
		if !keys[key] {
			t.Fatalf("display_order carries unknown key %q", key)
		}
	}
}
