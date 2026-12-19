// Command modelaccounts is the stdio bridge the quota_channels plugin calls
// once per tick: one JSON request on stdin (the facts modelaccounts.Discover
// needs — auth.json document, .env values, LiteLLM /model/info payload,
// Anthropic identities, prior ordinals) → one JSON verdict on stdout (the
// de-duplicated account list, ordinal bindings, and Anthropic profile probe
// requests).
//
// Exit codes: 0 verdict delivered; 2 unreadable or malformed request — the
// adapter treats that as "keep the legacy 4-provider behaviour this tick".
package main

import (
	"encoding/json"
	"fmt"
	"io"
	"os"

	"github.com/QuixThe2nd/hermes-ide/internal/modelaccounts"
)

func main() {
	os.Exit(dispatch(os.Args[1:], os.Stdin, os.Stdout, os.Stderr))
}

// dispatch serves the one auxiliary mode before the bridge: the adapter
// calls `-print-env-vars` to learn the registry .env allowlist it filters
// bridge inputs by, so unrelated secrets never enter this process.
func dispatch(args []string, stdin io.Reader, stdout, stderr io.Writer) int {
	if len(args) == 1 && args[0] == "-print-env-vars" {
		out, err := json.Marshal(modelaccounts.RegistryEnvVars())
		if err != nil {
			fmt.Fprintf(stderr, "modelaccounts: encoding env var allowlist: %v\n", err)
			return 2
		}
		if _, err := fmt.Fprintln(stdout, string(out)); err != nil {
			fmt.Fprintf(stderr, "modelaccounts: writing env var allowlist: %v\n", err)
			return 2
		}
		return 0
	}
	return run(stdin, stdout, stderr)
}

func run(stdin io.Reader, stdout, stderr io.Writer) int {
	raw, err := io.ReadAll(stdin)
	if err != nil {
		fmt.Fprintf(stderr, "modelaccounts: reading stdin: %v\n", err)
		return 2
	}
	var in modelaccounts.Inputs
	if err := json.Unmarshal(raw, &in); err != nil {
		fmt.Fprintf(stderr, "modelaccounts: parsing request: %v\n", err)
		return 2
	}
	out, err := json.Marshal(modelaccounts.Discover(in))
	if err != nil {
		fmt.Fprintf(stderr, "modelaccounts: encoding verdict: %v\n", err)
		return 2
	}
	if _, err := stdout.Write(append(out, '\n')); err != nil {
		fmt.Fprintf(stderr, "modelaccounts: writing verdict: %v\n", err)
		return 2
	}
	return 0
}
