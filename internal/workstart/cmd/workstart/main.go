// Command workstart replays one shared-table case
// (internal/workstart/testdata/workstart_cases.json) through the Go twin of
// the delegate_* work-start delivery-mode contract and prints the observable
// transcript as JSON. The Python contract test
// (tests/tools/test_workstart_go_contract.py) replays the SAME case through
// tools/async_delegation.py + tools/delegate_lane_tool.py and requires
// identical transcripts — the twin is the canonical statement, the runtime
// never shells out to it.
package main

import (
	"encoding/json"
	"fmt"
	"io"
	"os"

	"github.com/QuixThe2nd/hermes-ide/internal/workstart"
)

// run reads one case JSON from r, replays it, and writes the transcript to w.
func run(r io.Reader, w io.Writer) error {
	var c workstart.Case
	if err := json.NewDecoder(r).Decode(&c); err != nil {
		return fmt.Errorf("decode case: %w", err)
	}
	out, err := json.Marshal(workstart.Replay(c))
	if err != nil {
		return fmt.Errorf("encode transcript: %w", err)
	}
	_, err = fmt.Fprintln(w, string(out))
	return err
}

func main() {
	if err := run(os.Stdin, os.Stdout); err != nil {
		fmt.Fprintln(os.Stderr, "workstart:", err)
		os.Exit(2)
	}
}
