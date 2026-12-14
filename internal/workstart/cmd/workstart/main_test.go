package main

import (
	"bytes"
	"encoding/json"
	"strings"
	"testing"

	"github.com/QuixThe2nd/hermes-ide/internal/workstart"
)

func TestRunReplaysCaseFromStdin(t *testing.T) {
	in := `{"name":"interactive","kind":"work_start","session":{` +
		`"context_available":true,"async_delivery_supported":true},"want":{}}`
	var out bytes.Buffer
	if err := run(strings.NewReader(in), &out); err != nil {
		t.Fatalf("run: %v", err)
	}
	var transcript workstart.Transcript
	if err := json.Unmarshal(out.Bytes(), &transcript); err != nil {
		t.Fatalf("transcript is not JSON: %v (%q)", err, out.String())
	}
	if transcript.Background == nil || !*transcript.Background {
		t.Fatalf("interactive session must detach, got %s", out.String())
	}
}

func TestRunRejectsMalformedInput(t *testing.T) {
	var out bytes.Buffer
	if err := run(strings.NewReader("{not json"), &out); err == nil {
		t.Fatal("malformed case must fail, not silently replay garbage")
	}
}

func TestRunLaneRejectionTranscript(t *testing.T) {
	in := `{"name":"rejected","kind":"lane_outcome","session":{` +
		`"context_available":true,"async_delivery_supported":true},` +
		`"dispatch":{"status":"rejected","error":"pool at capacity"},"want":{}}`
	var out bytes.Buffer
	if err := run(strings.NewReader(in), &out); err != nil {
		t.Fatalf("run: %v", err)
	}
	var transcript workstart.Transcript
	if err := json.Unmarshal(out.Bytes(), &transcript); err != nil {
		t.Fatalf("transcript is not JSON: %v", err)
	}
	if transcript.Mode != string(workstart.LaneModeError) {
		t.Fatalf("mode = %q, want %q", transcript.Mode, workstart.LaneModeError)
	}
	if transcript.WorkStarted == nil || *transcript.WorkStarted {
		t.Fatal("rejected dispatch must report work_started=false")
	}
	if !strings.Contains(transcript.Error, "NO WORK WAS STARTED") {
		t.Fatalf("error not actionable: %q", transcript.Error)
	}
}
