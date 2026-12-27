package main

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"testing"
)

// cardJSON spells one per-event Card expectation without hand-counting
// characters: injected_chars is len(content), the same derivation the
// builder performs.
func cardJSON(kind, content, source string) string {
	return fmt.Sprintf(`{"kinds":[%q],"content":%q,"injected_chars":%d,`+
		`"sources":[%q]}`, kind, content, len(content), source)
}

// One op per request shape: every request the Python contract test can
// send must round-trip through run() to the documented output form. The
// shared-table VALUES are pinned by the package tests and the Python
// contract tests; these pin the cmd's request decoding itself.
func TestRunDecodesEveryOpShape(t *testing.T) {
	cases := []struct {
		name    string
		request string
		want    string
	}{
		{
			"heading",
			`{"op":"heading","kinds":["skill"],"memory_sourced":false,` +
				`"recalled_count":0,"meta":{"skill":"research"}}`,
			`["📚 Injecting skill (research)"]`,
		},
		{
			"heading_subdirectory_detail_template",
			`{"op":"heading","kinds":["subdirectory"],"memory_sourced":false,` +
				`"meta":{"subdirectory":"pkg/AGENTS.md"}}`,
			`["🗂️ Injecting pkg/AGENTS.md"]`,
		},
		{
			"heading_saved_notes_ignores_recalled_count",
			`{"op":"heading","kinds":["saved_notes"],"memory_sourced":true,` +
				`"recalled_count":2}`,
			`["📌 Injecting saved notes"]`,
		},
		{
			"llm_call_heading_first_attempt",
			`{"op":"llm_call_heading","model":"gpt-5.2","attempt":1}`,
			`"📤 Sending to gpt-5.2"`,
		},
		{
			"llm_call_heading_retry",
			`{"op":"llm_call_heading","model":"gpt-5.2","attempt":2}`,
			`"📤 Sending to gpt-5.2 (retry 2)"`,
		},
		{
			"llm_call_heading_bare_label",
			`{"op":"llm_call_heading"}`,
			`"📤 Sending to LLM provider"`,
		},
		{
			"llm_call_gate_open",
			`{"op":"llm_call_gate","tool_progress":true,"run_current":true,"interrupted":false}`,
			`true`,
		},
		{
			"llm_call_gate_progress_off",
			`{"op":"llm_call_gate","tool_progress":false,"run_current":true,"interrupted":false}`,
			`false`,
		},
		{
			"llm_call_gate_interrupted",
			`{"op":"llm_call_gate","tool_progress":true,"run_current":true,"interrupted":true}`,
			`false`,
		},
		{
			"llm_call_gate_missing_keys_default_closed",
			`{"op":"llm_call_gate"}`,
			`false`,
		},
		{
			"llm_call_retry_continues",
			`{"op":"llm_call_retry","base_request_id":"t:api:3","current_request_id":"t:api:3",` +
				`"base_attempt":1,"extra":1}`,
			`{"attempt":2,"emit":true}`,
		},
		{
			"llm_call_retry_stale_base_silent",
			`{"op":"llm_call_retry","base_request_id":"t:api:3","current_request_id":"t:api:4",` +
				`"base_attempt":1,"extra":1}`,
			`{"attempt":0,"emit":false}`,
		},
		{
			"llm_call_retry_missing_keys_default_closed",
			`{"op":"llm_call_retry"}`,
			`{"attempt":0,"emit":false}`,
		},
		{
			"text_queue_gate_open",
			`{"op":"text_queue_gate","tool_progress":true,"has_queue":true,` +
				`"native_cards":false,"can_edit":true}`,
			`true`,
		},
		{
			"text_queue_gate_native_cards",
			`{"op":"text_queue_gate","tool_progress":true,"has_queue":true,` +
				`"native_cards":true,"can_edit":true}`,
			`false`,
		},
		{
			"text_queue_gate_missing_keys_default_closed",
			`{"op":"text_queue_gate"}`,
			`false`,
		},
		{
			"turn_trigger",
			`{"op":"turn_trigger","events":[{"type":"completion","exit_code":2,"description":"run tests"}]}`,
			`{"kind":"completion","outcomes":["failed"],"description":"run tests","exit_code":2}`,
		},
		{
			"turn_trigger_unreadable_events",
			`{"op":"turn_trigger","events":["x",null]}`,
			`{"kind":"unknown"}`,
		},
		{
			"turn_trigger_row",
			`{"op":"turn_trigger_row","trigger":{"kind":"plugin","name":"say hunter2"},"secrets":["hunter2"]}`,
			`"⏰ Started by: plugin say ***"`,
		},
		{
			"turn_trigger_row_missing_trigger",
			`{"op":"turn_trigger_row"}`,
			`"⏰ Started by: an automatic event, not a message"`,
		},
		{
			"classify",
			`{"op":"classify","text":"[Continuing toward your standing goal]\nGoal: x"}`,
			`{"kind":"goal","detail":""}`,
		},
		{
			"steer_card",
			`{"op":"steer_card","text":"turn left"}`,
			cardJSON("steer", "turn left", "user"),
		},
		{
			"subdirectory_card",
			`{"op":"subdirectory_card","hints":"[Subdirectory context discovered: pkg/AGENTS.md]"}`,
			cardJSON("subdirectory",
				"[Subdirectory context discovered: pkg/AGENTS.md]", "tool_result"),
		},
		{
			"subdirectory_card_with_detail",
			`{"op":"subdirectory_card","hints":"[Subdirectory context discovered: pkg/AGENTS.md]",` +
				`"detail":"pkg/AGENTS.md"}`,
			`{"kinds":["subdirectory"],` +
				`"content":"[Subdirectory context discovered: pkg/AGENTS.md]",` +
				`"injected_chars":48,"sources":["tool_result"],` +
				`"meta":{"subdirectory":"pkg/AGENTS.md"}}`,
		},
		{
			"compaction_card",
			`{"op":"compaction_card","summary":"[CONTEXT SUMMARY]: story"}`,
			cardJSON("compaction", "[CONTEXT SUMMARY]: story", "session"),
		},
		{
			"assembled_card",
			`{"op":"assembled_card","kind":"skill","detail":"research",` +
				`"content":"skill body"}`,
			`{"kinds":["skill"],"content":"skill body","injected_chars":10,` +
				`"sources":["session"],"meta":{"skill":"research"}}`,
		},
		{
			"compaction_summary_silent",
			`{"op":"compaction_summary","before":[{"role":"user","content":"old"}],` +
				`"after":[{"role":"user","content":"old"}]}`,
			`{"summary":"","changed":false}`,
		},
		{
			"compaction_summary_new",
			`{"op":"compaction_summary","before":[],` +
				`"after":[{"role":"user","content":"[CONTEXT SUMMARY]: x"}]}`,
			`{"summary":"[CONTEXT SUMMARY]: x","changed":true}`,
		},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			var request map[string]any
			if err := json.Unmarshal([]byte(c.request), &request); err != nil {
				t.Fatalf("decode request: %v", err)
			}
			var stdout bytes.Buffer
			if err := run(request, &stdout); err != nil {
				t.Fatalf("run: %v", err)
			}
			assertJSONEquals(t, stdout.String(), c.want, c.name)
		})
	}
}

// TestSessionCardOpDerivesRealSha pins the sha-gating key the cmd emits:
// the sha256 hex of the composed content — the same derivation the package
// tests pin from the shared table. tool_count arrives as a plain int when
// a Go caller builds the request, and as a float64 after a JSON
// round-trip; both must count.
func TestSessionCardOpDerivesRealSha(t *testing.T) {
	for _, toolCount := range []any{2, float64(2)} {
		request := map[string]any{
			"op": "session_card",
			"sections": []any{
				map[string]any{"kind": "identity", "detail": "soul"},
				map[string]any{"kind": "timestamp"},
			},
			"ephemeral":  true,
			"tool_count": toolCount,
		}
		var stdout bytes.Buffer
		if err := run(request, &stdout); err != nil {
			t.Fatalf("run(tool_count=%v): %v", toolCount, err)
		}
		var out struct {
			Card struct {
				Content string `json:"content"`
			} `json:"card"`
			SHA string `json:"sha"`
		}
		if err := json.Unmarshal(stdout.Bytes(), &out); err != nil {
			t.Fatalf("decode output %q: %v", stdout.String(), err)
		}
		content := "🪪 SOUL.md\n🕐 Timestamp\n" +
			"🧵 Session context (ephemeral)\n🔧 2 tool schemas"
		if out.Card.Content != content {
			t.Errorf("content = %q, want %q", out.Card.Content, content)
		}
		sum := sha256.Sum256([]byte(content))
		if want := hex.EncodeToString(sum[:]); out.SHA != want {
			t.Errorf("sha = %s, want %s", out.SHA, want)
		}
	}
}

// TestUnknownOpFailsClosed proves an unrecognized op is an error, not a
// silent empty success the Python bridge could mistake for parity.
func TestUnknownOpFailsClosed(t *testing.T) {
	var stdout bytes.Buffer
	err := run(map[string]any{"op": "mystery"}, &stdout)
	if err == nil {
		t.Fatal("unknown op succeeded")
	}
	if stdout.Len() != 0 {
		t.Errorf("unknown op wrote %q before failing", stdout.String())
	}
}

// TestUnreadableTriggerFailsClosed proves a trigger of the wrong shape is an
// error too, so a contract case with a typo cannot pass as the generic row.
func TestUnreadableTriggerFailsClosed(t *testing.T) {
	var stdout bytes.Buffer
	err := run(map[string]any{"op": "turn_trigger_row", "trigger": map[string]any{"kind": 7.0}}, &stdout)
	if err == nil || stdout.Len() != 0 {
		t.Errorf("err = %v, output = %q; want an error and no output", err, stdout.String())
	}
}

func assertJSONEquals(t *testing.T, got, want, name string) {
	t.Helper()
	var g, w any
	if err := json.Unmarshal([]byte(got), &g); err != nil {
		t.Fatalf("%s: decode output %q: %v", name, got, err)
	}
	if err := json.Unmarshal([]byte(want), &w); err != nil {
		t.Fatalf("%s: decode expectation %q: %v", name, want, err)
	}
	gj, _ := json.Marshal(g)
	wj, _ := json.Marshal(w)
	if string(gj) != string(wj) {
		t.Errorf("%s: output = %s, want %s", name, gj, wj)
	}
}
