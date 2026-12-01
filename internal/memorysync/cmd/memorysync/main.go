// Command memorysync replays one shared-table case
// (testdata/sync_cases.json) through the Go twin of the memory-boundary
// substitution contract and prints the observable result as JSON. The
// Python contract test (tests/agent/test_memory_skill_scaffolding.py)
// replays the SAME cases through
// agent/memory_manager.goal_continuation_memory_user_content and requires
// identical outputs. Production never shells out to this binary —
// deployments (pip, docker) carry no Go toolchain, the same arrangement as
// every other internal/* twin.
//
// Request shape (one JSON object on stdin):
//
//	{"op": "sync_user_content", "text": "…", "kind": "goal"}
//	 → prints {"user_content": "…"}.
package main

import (
	"encoding/json"
	"fmt"
	"io"
	"os"

	"github.com/QuixThe2nd/hermes-ide/internal/memorysync"
)

func main() {
	if err := run(os.Stdin, os.Stdout); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}

func run(stdin io.Reader, stdout io.Writer) error {
	var request map[string]any
	if err := json.NewDecoder(stdin).Decode(&request); err != nil {
		return fmt.Errorf("decode request: %w", err)
	}
	if op, _ := request["op"].(string); op != "sync_user_content" {
		return fmt.Errorf("unknown op %q", op)
	}
	text, _ := request["text"].(string)
	kind, _ := request["kind"].(string)
	return json.NewEncoder(stdout).Encode(map[string]any{
		"user_content": memorysync.SyncUserContent(text, kind),
	})
}
