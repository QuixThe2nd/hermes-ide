// Command lanereview is the executable form of internal/lanereview: one JSON
// request on stdin, one JSON answer on stdout.
//
//	{"op":"parse_slot","raw":<config value>}
//	  → the normalized slot object, or null when the value names no reviewer
//	{"op":"parse_verdict","text":"..."}
//	  → {"status":"approved|blocked|failed","detail":"..."}
//	{"op":"build_prompt","task":"...","report":"...","read_repo":true}
//	  → the reviewer prompt as a JSON string
//
// Production surfaces do not shell out to this binary: hermes_cli/lanereview.py
// is the twin the runtime calls (pip and docker deployments carry no Go
// toolchain). The contract test in tests/hermes_cli/test_lanereview_contract.py
// pipes the shared table through this binary and asserts the twin answers
// identically.
package main

import (
	"encoding/json"
	"fmt"
	"os"

	"github.com/QuixThe2nd/hermes-ide/internal/lanereview"
)

// request carries every op's fields in one typed shape so extra keys are
// ignored rather than fatal.
type request struct {
	Op       string          `json:"op"`
	Raw      json.RawMessage `json:"raw"`
	Text     string          `json:"text"`
	Task     string          `json:"task"`
	Report   string          `json:"report"`
	ReadRepo bool            `json:"read_repo"`
}

func main() {
	os.Exit(run())
}

// run is the whole command, extracted for tests: read one request, write one
// answer, return the process exit code (2 for an unreadable request or an
// unknown op).
func run() int {
	var req request
	if err := json.NewDecoder(os.Stdin).Decode(&req); err != nil {
		fmt.Fprintf(os.Stderr, "lanereview: invalid request: %v\n", err)
		return 2
	}
	encoder := json.NewEncoder(os.Stdout)
	switch req.Op {
	case "parse_slot":
		slot, ok := lanereview.ParseSlot(req.Raw)
		var value any
		if ok {
			value = slot
		}
		return emit(encoder, value)
	case "parse_verdict":
		status, detail := lanereview.ParseVerdict(req.Text)
		return emit(encoder, map[string]string{"status": status, "detail": detail})
	case "build_prompt":
		return emit(encoder, lanereview.BuildPrompt(req.Task, req.Report, req.ReadRepo))
	default:
		fmt.Fprintf(os.Stderr, "lanereview: unknown op %q\n", req.Op)
		return 2
	}
}

func emit(encoder *json.Encoder, value any) int {
	if err := encoder.Encode(value); err != nil {
		fmt.Fprintf(os.Stderr, "lanereview: encode failed: %v\n", err)
		return 2
	}
	return 0
}
