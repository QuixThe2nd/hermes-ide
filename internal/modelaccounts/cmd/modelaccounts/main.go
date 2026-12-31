// Command modelaccounts is the stdio bridge the quota_channels plugin calls
// once per tick: one JSON request on stdin (the facts modelaccounts.Discover
// needs — auth.json document, .env values, LiteLLM /model/info payload,
// Anthropic identities, prior ordinals) → one JSON verdict on stdout (the
// de-duplicated account list, ordinal bindings, and Anthropic profile probe
// requests).
//
// Exit codes: 0 verdict delivered; 2 unreadable or malformed request — the
// adapter treats that as "keep the legacy 4-provider behaviour this tick".
//
// Auxiliary modes: `-quota-label` turns one modelaccounts.QuotaReset on stdin
// into {"label": "2h/5h"} on stdout, with the exit codes above (2 keeps the
// adapter's plain countdown). `-kimi-quota` turns one modelaccounts.KimiRequest
// into {"remaining": 0, "reset_seconds": 7200}, or {"error": "..."} when Kimi's
// reply is unreadable; exit 2 is a read error to the adapter too. `-wall-moves`
// turns one modelaccounts.WallRequest into {"moves": [{"id": "1", "position":
// 0}]}, or {"error": "..."} when a row has no channel; without a reply the
// adapter leaves the wall as it is.
// `-check-quota-endpoint -base-url URL -route-id ID -key-env VAR` smoke-tests
// the proxy's mounted read-only quota endpoint after a deploy (0 ok; 2
// usage/transport; 3 auth rejected; 4 unknown route; 5 mounted but not serving
// the GET contract).
package main

import (
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"io"
	"os"
	"strings"

	"github.com/QuixThe2nd/hermes-ide/internal/modelaccounts"
)

func main() {
	os.Exit(dispatch(os.Args[1:], os.Stdin, os.Stdout, os.Stderr))
}

// modes are the flags the adapter calls on their own: `-print-env-vars` is the
// registry .env allowlist it filters bridge inputs by, so unrelated secrets
// never enter this process, `-quota-label` renders a row's countdown,
// `-kimi-quota` reads Kimi's usage reply and `-wall-moves` orders the wall.
var modes = map[string]func(stdin io.Reader, stdout, stderr io.Writer) int{
	"-print-env-vars": func(_ io.Reader, stdout, stderr io.Writer) int {
		return reply(stdout, stderr, modelaccounts.RegistryEnvVars())
	},
	"-quota-label": func(stdin io.Reader, stdout, stderr io.Writer) int {
		return exchange(stdin, stdout, stderr, func(reset modelaccounts.QuotaReset) any {
			return map[string]string{"label": reset.Label()}
		})
	},
	"-kimi-quota": func(stdin io.Reader, stdout, stderr io.Writer) int {
		return exchange(stdin, stdout, stderr, func(request modelaccounts.KimiRequest) any {
			quota, err := request.Quota()
			if err != nil {
				return map[string]string{"error": err.Error()}
			}
			return quota
		})
	},
	"-wall-moves": func(stdin io.Reader, stdout, stderr io.Writer) int {
		return exchange(stdin, stdout, stderr, func(request modelaccounts.WallRequest) any {
			moves, err := request.Moves()
			if err != nil {
				return map[string]string{"error": err.Error()}
			}
			return map[string][]modelaccounts.PositionMove{"moves": moves}
		})
	},
}

// dispatch serves the auxiliary modes before the bridge; deploy tooling calls
// `-check-quota-endpoint` to smoke-test the mounted quota endpoint.
func dispatch(args []string, stdin io.Reader, stdout, stderr io.Writer) int {
	if len(args) >= 1 && args[0] == "-check-quota-endpoint" {
		return runQuotaProbe(args[1:], stdout, stderr)
	}
	if len(args) == 1 && modes[args[0]] != nil {
		return modes[args[0]](stdin, stdout, stderr)
	}
	return run(stdin, stdout, stderr)
}

// runQuotaProbe smoke-tests the LiteLLM proxy's read-only quota endpoint the
// way the adapter queries it at tick time. The admin key is read from the
// named environment variable — the value never appears on argv.
func runQuotaProbe(args []string, stdout, stderr io.Writer) int {
	fs := flag.NewFlagSet("check-quota-endpoint", flag.ContinueOnError)
	fs.SetOutput(stderr)
	baseURL := fs.String("base-url", "", "LiteLLM proxy base URL (required)")
	routeID := fs.String("route-id", "", "deployment route id to probe (required)")
	keyEnv := fs.String("key-env", "", "name of the environment variable holding the LiteLLM admin key (required)")
	if err := fs.Parse(args); err != nil {
		return 2
	}
	if *baseURL == "" || *routeID == "" || *keyEnv == "" {
		fmt.Fprintln(stderr, "modelaccounts: -check-quota-endpoint requires -base-url, -route-id and -key-env")
		return 2
	}
	key := strings.TrimSpace(os.Getenv(*keyEnv))
	if key == "" {
		fmt.Fprintf(stderr, "modelaccounts: env var %s is unset or empty\n", *keyEnv)
		return 2
	}
	probe := modelaccounts.CheckQuotaEndpoint(context.Background(), nil, *baseURL, *routeID, key)
	if probe.Verdict == modelaccounts.ProbeOK {
		fmt.Fprintf(stdout, "quota probe ok: route=%s remaining=%d reset_seconds=%g\n", *routeID, probe.Remaining, probe.ResetSeconds)
		return 0
	}
	fmt.Fprintf(stderr, "quota probe %s: %s\n", probe.Verdict, probe.Detail)
	switch probe.Verdict {
	case modelaccounts.ProbeAuthRejected:
		return 3
	case modelaccounts.ProbeUnknownRoute:
		return 4
	case modelaccounts.ProbeWiringBroken, modelaccounts.ProbeBadPayload:
		return 5
	default: // ProbeTransportError
		return 2
	}
}

func run(stdin io.Reader, stdout, stderr io.Writer) int {
	return exchange(stdin, stdout, stderr, func(in modelaccounts.Inputs) any {
		return modelaccounts.Discover(in)
	})
}

// exchange answers one JSON request on stdin with one JSON reply on stdout.
func exchange[T any](stdin io.Reader, stdout, stderr io.Writer, answer func(T) any) int {
	raw, err := io.ReadAll(stdin)
	if err != nil {
		fmt.Fprintf(stderr, "modelaccounts: reading stdin: %v\n", err)
		return 2
	}
	var request T
	if err := json.Unmarshal(raw, &request); err != nil {
		fmt.Fprintf(stderr, "modelaccounts: parsing request: %v\n", err)
		return 2
	}
	return reply(stdout, stderr, answer(request))
}

func reply(stdout, stderr io.Writer, value any) int {
	out, err := json.Marshal(value)
	if err != nil {
		fmt.Fprintf(stderr, "modelaccounts: encoding reply: %v\n", err)
		return 2
	}
	if _, err := stdout.Write(append(out, '\n')); err != nil {
		fmt.Fprintf(stderr, "modelaccounts: writing reply: %v\n", err)
		return 2
	}
	return 0
}
