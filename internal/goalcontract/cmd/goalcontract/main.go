// Command goalcontract is the executable form of internal/goalcontract: it
// reads one JSON request on stdin and writes {"text": "..."} on stdout.
//
// hermes_cli/goal_contract_bridge.py runs it during context compaction. When it
// cannot run, compaction keeps every contract field with its origin marked.
//
// Exit codes:
//
//	0  reduced text written to stdout
//	2  unreadable request, or a template without the expected slots
package main

import (
	"encoding/json"
	"fmt"
	"io"
	"os"

	"github.com/QuixThe2nd/hermes-ide/internal/goalcontract"
)

type response struct {
	Text string `json:"text"`
}

func run(in io.Reader, out io.Writer) error {
	var req goalcontract.Request
	if err := json.NewDecoder(in).Decode(&req); err != nil {
		return fmt.Errorf("invalid request: %w", err)
	}
	text, err := goalcontract.Reduce(req)
	if err != nil {
		return err
	}
	return json.NewEncoder(out).Encode(response{Text: text})
}

func main() {
	if err := run(os.Stdin, os.Stdout); err != nil {
		fmt.Fprintln(os.Stderr, "goalcontract:", err)
		os.Exit(2)
	}
}
