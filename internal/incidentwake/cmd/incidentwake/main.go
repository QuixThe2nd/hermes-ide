// Command incidentwake is the executable form of the incident wake
// decision: it reads one DecideRequest as JSON on stdin and writes the
// DecideResponse as JSON on stdout. The Python consumer
// (plugins/inbox_sparks) runs it via the gateway/gobuild.py HelperBinary
// bridge; deployments without a Go toolchain degrade to "no wake" on the
// consumer side, never to a crash on the fatal path.
//
// Request shape (one JSON object), all fields optional:
//
//	{"platform": "discord", "error_code": "discord_token_lock",
//	 "error_message": "…", "retryable": false, "cooldown_seconds": 3600,
//	 "now": 1735000000, "journal": [{"identity": "…", "woke_at": 1}],
//	 "extra_secrets": ["literal-credential", …]}
//
// The output is the full DecideResponse, every field always present:
//
//	{"action": "wake|suppress|drop", "identity": "platform|code",
//	 "reason": "…", "redacted_message": "…"}
package main

import (
	"encoding/json"
	"fmt"
	"io"
	"os"

	"github.com/QuixThe2nd/hermes-ide/internal/incidentwake"
)

// render maps one raw request onto its decision. Kept separate from main so
// the request mapping is testable in-process — the same shape the Python
// contract test runs against the built binary.
func render(raw []byte) ([]byte, error) {
	var in incidentwake.DecideRequest
	if err := json.Unmarshal(raw, &in); err != nil {
		return nil, fmt.Errorf("unreadable request: %w", err)
	}
	out, err := json.Marshal(incidentwake.Decide(in))
	if err != nil {
		return nil, fmt.Errorf("unrenderable decision: %w", err)
	}
	return out, nil
}

func main() {
	raw, err := io.ReadAll(os.Stdin)
	if err != nil {
		fmt.Fprintf(os.Stderr, "incidentwake: reading stdin: %v\n", err)
		os.Exit(2)
	}
	out, err := render(raw)
	if err != nil {
		fmt.Fprintf(os.Stderr, "incidentwake: %v\n", err)
		os.Exit(2)
	}
	os.Stdout.Write(out)
	os.Stdout.Write([]byte("\n"))
}
