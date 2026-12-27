// Command injectionlabels is the executable form of the canonical Go twin:
// it reads one request as JSON on stdin and writes the rendered result to
// stdout.
//
// This is the bridge the Python tree executes: the contract tests in
// tests/gateway/test_context_injection_labels.py pipe every shared-table
// record (testdata/labels.json) through this binary and assert the Python
// twins — gateway/context_injection_labels.py for headings and
// classification, agent/context_injection_cards.py for the card payloads —
// produce the identical output, so the Python modules (the ones the
// runtime renders with) are pinned against the RUNNING Go implementation,
// not merely against the table. Production never shells out to it:
// deployments (pip, docker) carry no Go toolchain, the same reason every
// other internal/* twin is executed by tests rather than at runtime.
//
// Request shapes (one JSON object, "op" selects):
//
//	{"op": "heading", "kinds": ["skill"], "memory_sourced": false,
//	 "recalled_count": 0, "meta": {"skill": "research"}}
//	 → prints the heading lines as a JSON array.
//
//	{"op": "llm_call_heading", "model": "gpt-5.2", "attempt": 2}
//	 → prints the per-call progress line as a JSON string.
//
//	{"op": "llm_call_gate", "tool_progress": true, "run_current": true,
//	 "interrupted": false}
//	 → prints the render decision as a JSON bool.
//	{"op": "llm_call_retry", "base_request_id": "t:api:3",
//	 "current_request_id": "t:api:3", "base_attempt": 1, "extra": 1}
//	 → prints {"attempt": 2, "emit": true} — the continued row number
//	   for a transport retry inside the announced call.
//
//	{"op": "text_queue_gate", "tool_progress": true, "has_queue": true,
//	 "native_cards": false, "can_edit": true}
//	 → prints as a JSON bool whether a status line may ride the text
//	   progress queue (false: send it directly).
//
//	{"op": "classify", "text": "[Continuing toward your standing goal]…"}
//	 → prints {"kind": "goal", "detail": ""}.
//
//	{"op": "steer_card", "text": "…"}        → prints the Card JSON.
//	{"op": "subdirectory_card", "hints": "…", "detail": "pkg/AGENTS.md"}
//	                                         → prints the Card JSON.
//	{"op": "compaction_card", "summary": "…"} → prints the Card JSON.
//	{"op": "assembled_card", "kind": "skill", "detail": "research",
//	 "content": "…"}                          → prints the Card JSON.
//
//	{"op": "session_card", "sections": [{"kind": "identity",
//	 "detail": "soul"}], "ephemeral": false, "tool_count": 2}
//	 → prints {"card": {…}, "sha": "…"} — the inventory card and its
//	   sha-gating key.
//
//	{"op": "compaction_summary", "before": [{"role": "user",
//	 "content": "…"}], "after": […]}
//	 → prints {"summary": "…", "changed": true} (summary "" when the
//	   flagged row carried no content).
//
//	{"op": "turn_trigger", "events": [{"type": "completion",
//	 "exit_code": 2, "description": "run tests"}]}
//	 → prints the TurnTrigger JSON: what started a turn that delivers
//	   these events.
//
//	{"op": "turn_trigger_row", "trigger": {"kind": "loop"},
//	 "secrets": ["hunter2"]}
//	 → prints the progress card's first row as a JSON string, with each
//	   secret scrubbed to "***" the way the caller's redactor would.
package main

import (
	"encoding/json"
	"fmt"
	"github.com/QuixThe2nd/hermes-ide/internal/injectionlabels"
	"io"
	"os"
	"strings"
)

func main() {
	var request map[string]any
	if err := json.NewDecoder(os.Stdin).Decode(&request); err != nil {
		fmt.Fprintf(os.Stderr, "injectionlabels: unreadable request: %v\n", err)
		os.Exit(2)
	}
	if err := run(request, os.Stdout); err != nil {
		fmt.Fprintf(os.Stderr, "injectionlabels: %v\n", err)
		os.Exit(2)
	}
}

func run(request map[string]any, stdout io.Writer) error {
	encode := func(v any) error {
		return json.NewEncoder(stdout).Encode(v)
	}
	switch op, _ := request["op"].(string); op {
	case "heading":
		return encode(injectionlabels.HeadingLines(
			stringValues(request["kinds"]),
			boolValue(request["memory_sourced"]),
			intValue(request["recalled_count"]),
			stringMap(request["meta"]),
		))
	case "llm_call_heading":
		return encode(injectionlabels.LLMCallHeading(
			stringValue(request["model"]), intValue(request["attempt"])))
	case "llm_call_gate":
		return encode(injectionlabels.LLMCallGate(
			boolValue(request["tool_progress"]), boolValue(request["run_current"]),
			boolValue(request["interrupted"])))
	case "llm_call_retry":
		attempt, emit := injectionlabels.LLMCallRetryAttempt(
			stringValue(request["base_request_id"]), stringValue(request["current_request_id"]),
			intValue(request["base_attempt"]), intValue(request["extra"]))
		return encode(map[string]any{"attempt": attempt, "emit": emit})
	case "text_queue_gate":
		return encode(injectionlabels.TextQueueGate(
			boolValue(request["tool_progress"]), boolValue(request["has_queue"]),
			boolValue(request["native_cards"]), boolValue(request["can_edit"])))
	case "classify":
		kind, detail := injectionlabels.ClassifyUserMessage(stringValue(request["text"]))
		return encode(map[string]string{"kind": kind, "detail": detail})
	case "steer_card":
		return encode(injectionlabels.SteerCard(stringValue(request["text"])))
	case "subdirectory_card":
		return encode(injectionlabels.SubdirectoryCard(
			stringValue(request["hints"]), stringValue(request["detail"])))
	case "compaction_card":
		return encode(injectionlabels.CompactionCard(stringValue(request["summary"])))
	case "assembled_card":
		return encode(injectionlabels.AssembledUserMessageCard(
			stringValue(request["kind"]), stringValue(request["detail"]),
			stringValue(request["content"]),
		))
	case "session_card":
		card, sha := injectionlabels.SessionInventoryCard(
			sectionsFromRequest(request["sections"]),
			boolValue(request["ephemeral"]),
			intValue(request["tool_count"]),
		)
		return encode(map[string]any{"card": card, "sha": sha})
	case "compaction_summary":
		summary, changed := injectionlabels.NewCompactionSummary(
			messagesFromRequest(request["before"]),
			messagesFromRequest(request["after"]),
		)
		return encode(map[string]any{"summary": summary, "changed": changed})
	case "turn_trigger":
		return encode(injectionlabels.NewTurnTrigger(eventsFromRequest(request["events"])))
	case "turn_trigger_row":
		trigger, err := triggerFromRequest(request["trigger"])
		if err != nil {
			return err
		}
		return encode(trigger.Row(scrubber(stringValues(request["secrets"]))))
	default:
		return fmt.Errorf("unknown op %q", op)
	}
}

// eventsFromRequest keeps a row that is not an object as a nil event, which
// the contract must also survive.
func eventsFromRequest(v any) []map[string]any {
	rows, _ := v.([]any)
	events := make([]map[string]any, 0, len(rows))
	for _, row := range rows {
		event, _ := row.(map[string]any)
		events = append(events, event)
	}
	return events
}

func triggerFromRequest(v any) (injectionlabels.TurnTrigger, error) {
	var trigger injectionlabels.TurnTrigger
	raw, err := json.Marshal(v)
	if err == nil {
		err = json.Unmarshal(raw, &trigger)
	}
	if err != nil {
		return trigger, fmt.Errorf("unreadable trigger: %w", err)
	}
	return trigger, nil
}

// scrubber stands in for the caller's secret redaction.
func scrubber(secrets []string) func(string) string {
	return func(text string) string {
		for _, secret := range secrets {
			text = strings.ReplaceAll(text, secret, "***")
		}
		return text
	}
}

func sectionsFromRequest(v any) []injectionlabels.Section {
	rows, _ := v.([]any)
	sections := make([]injectionlabels.Section, 0, len(rows))
	for _, row := range rows {
		m, _ := row.(map[string]any)
		sections = append(sections, injectionlabels.Section{
			Kind:   stringValue(m["kind"]),
			Detail: stringValue(m["detail"]),
		})
	}
	return sections
}

func messagesFromRequest(v any) []injectionlabels.Message {
	rows, _ := v.([]any)
	messages := make([]injectionlabels.Message, 0, len(rows))
	for _, row := range rows {
		m, _ := row.(map[string]any)
		msg := injectionlabels.Message{
			Role:              stringValue(m["role"]),
			CompressedSummary: boolValue(m[injectionlabels.CompressedSummaryMetadataKey]),
		}
		if content, present := m["content"]; present && content != nil {
			rendered := stringValue(content)
			msg.Content = &rendered
		}
		messages = append(messages, msg)
	}
	return messages
}

func stringValue(v any) string {
	s, _ := v.(string)
	return s
}

func stringValues(v any) []string {
	items, _ := v.([]any)
	out := make([]string, 0, len(items))
	for _, item := range items {
		s, _ := item.(string)
		out = append(out, s)
	}
	return out
}

func stringMap(v any) map[string]string {
	m, _ := v.(map[string]any)
	out := make(map[string]string, len(m))
	for k, val := range m {
		out[k] = stringValue(val)
	}
	return out
}

func boolValue(v any) bool {
	b, _ := v.(bool)
	return b
}

func intValue(v any) int {
	switch n := v.(type) {
	case int:
		return n
	case float64:
		return int(n)
	case json.Number:
		i, _ := n.Int64()
		return int(i)
	}
	return 0
}
