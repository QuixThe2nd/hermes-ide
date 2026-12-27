package main

import (
	"bytes"
	"encoding/json"
	"os"
	"reflect"
	"strings"
	"testing"
)

// wireCase keeps a table row as raw JSON, so that the request reaches the
// command with the field names the table and the hub use.
type wireCase map[string]json.RawMessage

func loadWireCases(t *testing.T, path string) []wireCase {
	t.Helper()
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	var table struct {
		Cases []wireCase `json:"cases"`
	}
	if err := json.Unmarshal(data, &table); err != nil {
		t.Fatal(err)
	}
	if len(table.Cases) == 0 {
		t.Fatalf("%s is empty", path)
	}
	return table.Cases
}

// checkWire sends one request and compares every field the case expects.
func checkWire(t *testing.T, tc wireCase, request any) {
	t.Helper()
	input, err := json.Marshal(request)
	if err != nil {
		t.Fatal(err)
	}
	var out bytes.Buffer
	if err := answer(bytes.NewReader(input), &out); err != nil {
		t.Fatal(err)
	}
	var got, want map[string]any
	if err := json.Unmarshal(out.Bytes(), &got); err != nil {
		t.Fatalf("response is not JSON: %v\n%s", err, out.String())
	}
	if err := json.Unmarshal(tc["expect"], &want); err != nil {
		t.Fatal(err)
	}
	for field, value := range want {
		if answered, ok := got[field]; !ok || !reflect.DeepEqual(answered, value) {
			t.Errorf("%s = %v, want %v", field, answered, value)
		}
	}
}

func caseName(t *testing.T, tc wireCase) string {
	t.Helper()
	var name string
	if err := json.Unmarshal(tc["name"], &name); err != nil {
		t.Fatal(err)
	}
	return name
}

func TestGenerationRequestsAnswerTheSharedTable(t *testing.T) {
	for _, tc := range loadWireCases(t, "../../testdata/cases.json") {
		t.Run(caseName(t, tc), func(t *testing.T) {
			request := wireCase{"generations": tc["generations"], "me": tc["me"]}
			if pidFile, ok := tc["pid_file"]; ok {
				request["pid_file"] = pidFile
			}
			checkWire(t, tc, request)
		})
	}
}

func TestRegistryRequestsAnswerTheSharedTable(t *testing.T) {
	for _, tc := range loadWireCases(t, "../../testdata/registry-cases.json") {
		t.Run(caseName(t, tc), func(t *testing.T) {
			checkWire(t, tc, map[string]wireCase{"registry": {
				"rows": tc["rows"], "me": tc["me"], "probes": tc["probes"],
			}})
		})
	}
}

// TestRegistryRequestTakesOverOnlyItsOwnLine: the PID file may name an
// ancestor known from the snapshot alone, but never a live stranger.
func TestRegistryRequestTakesOverOnlyItsOwnLine(t *testing.T) {
	const registry = `"registry": {
		"rows": [{"pid": 102, "predecessor_pid": 101}, {"pid": 103, "predecessor_pid": 102}],
		"me": {"pid": 103, "predecessor": 102}}`
	for holder, want := range map[string]string{
		`{"pid": 101, "live": true}`:  `"takeover":true`,
		`{"pid": 102, "live": true}`:  `"takeover":true`,
		`{"pid": 900, "live": true}`:  `"takeover":false`,
		`{"pid": 900, "live": false}`: `"takeover":true`,
	} {
		var out bytes.Buffer
		if err := answer(strings.NewReader(`{`+registry+`, "pid_file": `+holder+`}`), &out); err != nil {
			t.Fatal(err)
		}
		if !strings.Contains(out.String(), want) {
			t.Errorf("PID file %s: got %s, want %s", holder, out.String(), want)
		}
	}
}

func TestUndecidableRequestsAreRefused(t *testing.T) {
	for name, input := range map[string]string{
		"not JSON":        `generations`,
		"empty input":     ``,
		"both forms":      `{"generations": [{"pid": 1, "live": true}], "me": 1, "registry": {"me": {"pid": 1}}}`,
		"pid as a string": `{"me": "101"}`,
	} {
		t.Run(name, func(t *testing.T) {
			var out bytes.Buffer
			if err := answer(strings.NewReader(input), &out); err == nil {
				t.Errorf("accepted, answered %s", out.String())
			}
			if out.Len() != 0 {
				t.Errorf("a refused request still wrote %s", out.String())
			}
		})
	}
}
