package main

import (
	"encoding/json"
	"testing"

	"github.com/QuixThe2nd/hermes-ide/internal/incidentwake"
)

func TestRenderRoundTrip(t *testing.T) {
	raw := []byte(`{"platform":"discord","error_code":"discord_token_lock","error_message":"bad sk-live-ABC123def456","retryable":false,"cooldown_seconds":3600,"now":1000000,"journal":[],"extra_secrets":[]}`)
	out, err := render(raw)
	if err != nil {
		t.Fatalf("render: %v", err)
	}
	var resp incidentwake.DecideResponse
	if err := json.Unmarshal(out, &resp); err != nil {
		t.Fatalf("unmarshal: %v", err)
	}
	if resp.Action != incidentwake.ActionWake {
		t.Fatalf("action=%q want wake", resp.Action)
	}
	if resp.Identity != "discord|discord_token_lock" {
		t.Fatalf("identity=%q", resp.Identity)
	}
	if resp.RedactedMessage == "bad sk-live-ABC123def456" {
		t.Fatal("message not redacted")
	}
}

func TestRenderRejectsGarbage(t *testing.T) {
	if _, err := render([]byte("not json")); err == nil {
		t.Fatal("garbage input must error")
	}
}
