// Command renamememory is the stdio bridge gateway/rename_memory.py calls for
// each profile that has not finished its memory update: one JSON
// renamememory.Request on stdin, one JSON renamememory.Verdict on stdout.
//
// Exit codes: 0 verdict delivered; 1 the profile's state could not be read or
// saved, so nothing may run; 2 malformed request.
package main

import (
	"encoding/json"
	"fmt"
	"io"
	"os"
	"time"

	"github.com/QuixThe2nd/hermes-ide/internal/renamememory"
)

func main() {
	os.Exit(run(os.Stdin, os.Stdout, os.Stderr))
}

func run(stdin io.Reader, stdout, stderr io.Writer) int {
	var req renamememory.Request
	if err := json.NewDecoder(stdin).Decode(&req); err != nil {
		fmt.Fprintf(stderr, "renamememory: parsing request: %v\n", err)
		return 2
	}
	verdict, err := renamememory.Plan(req, time.Now())
	if err != nil {
		fmt.Fprintf(stderr, "renamememory: %v\n", err)
		return 1
	}
	if err := json.NewEncoder(stdout).Encode(verdict); err != nil {
		fmt.Fprintf(stderr, "renamememory: writing verdict: %v\n", err)
		return 1
	}
	return 0
}
