package main

import (
	"bytes"
	"encoding/json"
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
