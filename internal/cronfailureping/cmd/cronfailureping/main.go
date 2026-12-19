// Command cronfailureping is the executable form of the canonical Go
// twin: it reads one ping-decision input as JSON on stdin and writes the
// rendered decision as JSON on stdout.
//
// This is the bridge the Python tree executes: the contract test in
// tests/cron/test_failure_notice_go_twins.py pipes every shared-table
// record (testdata/cases.json) through this binary and asserts
// cron/failure_mention.py renders the identical decision, so the Python
// module — the one the scheduler decides with — is pinned against the
// RUNNING Go implementation, not merely against the table. Production
// installs do not shell out to it: deployments (pip, docker) carry no Go
// toolchain, the same reason every other internal/* twin is executed by
// tests rather than at runtime.
//
// Request shape (one JSON object):
//
//	{"for_failure": true, "target_platform": "discord",
//	 "origin_platform": "discord", "origin_user_id": "111222333444555666"}
//
// The output is the full Decision object, every field always present:
//
//	{"mention_user_id": "111222333444555666"}
package main

import (
	"encoding/json"
	"fmt"
	"io"
	"os"

	"github.com/QuixThe2nd/hermes-ide/internal/cronfailureping"
)

// render maps one raw request onto its rendered decision. Kept separate
// from main so the cmd layer's request mapping is testable in-process —
// the same proof the Python contract test runs against the built binary.
func render(raw []byte) ([]byte, error) {
	var in cronfailureping.Input
	if err := json.Unmarshal(raw, &in); err != nil {
		return nil, fmt.Errorf("unreadable request: %w", err)
	}
	out, err := json.Marshal(cronfailureping.Decide(in))
	if err != nil {
		return nil, fmt.Errorf("unrenderable decision: %w", err)
	}
	return out, nil
}

func main() {
	raw, err := io.ReadAll(os.Stdin)
	if err != nil {
		fmt.Fprintf(os.Stderr, "cronfailureping: reading stdin: %v\n", err)
		os.Exit(2)
	}
	out, err := render(raw)
	if err != nil {
		fmt.Fprintf(os.Stderr, "cronfailureping: %v\n", err)
		os.Exit(2)
	}
	fmt.Println(string(out))
}
