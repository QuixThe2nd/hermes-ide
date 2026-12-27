// Command generations is the executable form of the canonical Go twin: it
// reads one request as JSON on stdin and writes the decision results as
// JSON on stdout.
//
// This is the bridge the Python tree executes: the contract test in
// tests/gateway/test_generations_contract.py pipes every shared-table
// record (testdata/cases.json, testdata/registry-cases.json) through this
// binary and asserts gateway/generations.py computes identical answers, so
// the Python module — the one the runtime uses — is pinned against the
// RUNNING Go implementation, not merely the table. Production gateways do
// not shell out to it (deployments carry no Go toolchain), the same
// arrangement as every other internal/* twin.
//
// Request shape (one JSON object):
//
//	{"generations": [{"pid": 101, "predecessor": 0, "spawn_seq": 0,
//	  "attached": true, "draining": false, "live": true}, …],
//	 "me": 101, "pid_file": {"pid": 102, "live": true}}
//
// or, to have the array built from a hub's registry snapshot first:
//
//	{"registry": {"rows": [{"pid": 102, "predecessor_pid": 101,
//	   "attached": true, "gateway_home": "/srv/main", "ancestors": [101]}, …],
//	  "me": {"pid": 102, "predecessor": 101, "gateway_home": "/srv/main",
//	   "ancestors": [101]},
//	  "probes": [{"pid": 101, "live": false}]}}
//
// Response shape:
//
//	{"newest_live": 103, "restart_target": 103,
//	 "may_claim": false, "may_start_shared": true,
//	 "ancestors": [102, 101], "takeover": true, "line_continues": true,
//	 "describe": ["103: serving", "102: draining", "101: draining"]}
//
// "takeover" answers whether me may rewrite the PID file described by the
// "pid_file" field (absent field → no opinion, null). "line_continues"
// answers whether a newer generation than me runs; a live gateway in
// "pid_file" that the array does not know counts as one.
package main

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"

	"github.com/QuixThe2nd/hermes-ide/internal/generations"
)

type request struct {
	Generations []generations.Generation `json:"generations"`
	Me          int                      `json:"me"`
	Registry    *struct {
		Rows   []generations.RegistryRow `json:"rows"`
		Me     generations.Me            `json:"me"`
		Probes []generations.Probe       `json:"probes"`
	} `json:"registry"`
	PIDFile *struct {
		PID  int  `json:"pid"`
		Live bool `json:"live"`
	} `json:"pid_file"`
}

func main() {
	if err := answer(os.Stdin, os.Stdout); err != nil {
		fmt.Fprintf(os.Stderr, "generations: %v\n", err)
		os.Exit(2)
	}
}

// answer decides one request.
func answer(in io.Reader, out io.Writer) error {
	var req request
	if err := json.NewDecoder(in).Decode(&req); err != nil {
		return fmt.Errorf("unreadable request: %w", err)
	}
	array, me := generations.Array(req.Generations), req.Me
	if registry := req.Registry; registry != nil {
		if len(req.Generations) > 0 || req.Me != 0 {
			return errors.New("a request carries either generations or a registry snapshot")
		}
		me = registry.Me.PID
		array = generations.ArrayFromRegistry(registry.Rows, registry.Me, registry.Probes)
	}
	ancestors := array.AncestorsOf(me)
	holder := 0
	if req.PIDFile != nil && req.PIDFile.Live {
		holder = req.PIDFile.PID
	}

	response := map[string]any{
		"newest_live":      pidOf(array.NewestLive()),
		"restart_target":   pidOf(array.NewestLiveOther(me)),
		"may_claim":        array.MayClaimAuthority(me),
		"may_start_shared": array.MayStartSharedAdapters(me),
		"ancestors":        ancestors,
		"describe":         array.Describe(),
		"line_continues":   array.LineContinues(me, holder),
		"takeover":         nil,
	}
	if req.PIDFile != nil {
		response["takeover"] = generations.TakeoverAllowed(
			req.PIDFile.PID, req.PIDFile.Live, ancestors)
	}
	return json.NewEncoder(out).Encode(response)
}

func pidOf(g *generations.Generation) int {
	if g == nil {
		return 0
	}
	return g.PID
}
