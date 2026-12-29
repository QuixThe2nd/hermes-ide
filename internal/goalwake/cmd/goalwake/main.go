// Command goalwake answers one pass over a profile's parked goals: a
// goalwake.Request as JSON on stdin, a goalwake.Response as JSON on stdout.
// gateway/goal_wake.py runs it.
package main

import (
	"encoding/json"
	"fmt"
	"io"
	"os"

	"github.com/QuixThe2nd/hermes-ide/internal/goalwake"
)

func run(r io.Reader, w io.Writer) error {
	var req goalwake.Request
	if err := json.NewDecoder(r).Decode(&req); err != nil {
		return fmt.Errorf("decode request: %w", err)
	}
	resp, err := goalwake.Decide(req)
	if err != nil {
		return err
	}
	if err := json.NewEncoder(w).Encode(resp); err != nil {
		return fmt.Errorf("encode response: %w", err)
	}
	return nil
}

func main() {
	if err := run(os.Stdin, os.Stdout); err != nil {
		fmt.Fprintln(os.Stderr, "goalwake:", err)
		os.Exit(2)
	}
}
