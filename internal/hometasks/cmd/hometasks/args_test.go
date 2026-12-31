package main

import (
	"maps"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func createFields(wake map[string]any) map[string]any {
	return map[string]any{
		"title": "Build watch", "type": "reminder", "what": "nightly build",
		"hear_back": "build result", "stop_condition": "build reported", "wake": wake,
	}
}

func refused(t *testing.T, req map[string]any, field string) {
	t.Helper()
	resp, code := call(t, req)
	if text, _ := resp["error"].(string); code != 0 || resp["ok"] != false || !strings.Contains(text, field) {
		t.Errorf("code=%d resp=%v, want a refusal naming %q", code, resp, field)
	}
}

func TestBridgeRefusesUnusableCreateFields(t *testing.T) {
	srv := bridgeServer(t)
	defer srv.Close()
	due := map[string]any{"kind": "due", "due_at": "2026-12-25T09:00:00Z"}
	with := func(base, extra map[string]any) map[string]any {
		merged := maps.Clone(base)
		maps.Copy(merged, extra)
		return merged
	}
	for name, tc := range map[string]struct {
		create map[string]any
		field  string
	}{
		"unknown field":      {with(createFields(due), map[string]any{"due_at": "2h"}), "due_at"},
		"internal field":     {with(createFields(due), map[string]any{"state": "done"}), "state"},
		"other wake's field": {createFields(with(due, map[string]any{"job_id": "j1"})), "job_id"},
		"internal wake field": {createFields(map[string]any{
			"kind": "existing_job", "job_id": "j1", "job_owned": true}), "job_owned"},
		"null":  {with(createFields(due), map[string]any{"source_link": nil}), "source_link"},
		"blank": {with(createFields(due), map[string]any{"what": " \n"}), "what"},
	} {
		t.Run(name, func(t *testing.T) {
			req := baseReq(t, srv, "create")
			req["create"] = tc.create
			refused(t, req, tc.field)
			if _, err := os.Stat(filepath.Join(req["home"].(string), "home_server", "tasks.json")); err == nil {
				t.Error("a refused task was saved")
			}
		})
	}
}

func TestBridgeRefusesUnusableUpdateFields(t *testing.T) {
	srv := bridgeServer(t)
	defer srv.Close()
	req := baseReq(t, srv, "create")
	req["create"] = createFields(map[string]any{"kind": "due", "due_at": "2026-12-25T09:00:00Z", "repeat_every_seconds": 60})
	resp, _ := call(t, req)
	req["op"], req["ref"] = "update", resp["task"].(map[string]any)["id"]
	path := filepath.Join(req["home"].(string), "home_server", "tasks.json")
	before, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct {
		update map[string]any
		field  string
	}{
		{map[string]any{"at": "2h"}, "at"},
		{map[string]any{"wake": map[string]any{"kind": "due"}}, "wake"},
		{map[string]any{"repeat_seconds": 60}, "repeat_seconds"},
		{map[string]any{"title": ""}, "title"},
		{map[string]any{"title": "New", "what": "   "}, "what"},
		{map[string]any{"title": "New", "bogus": 1}, "bogus"},
		{map[string]any{"title": nil}, "title"},
		{map[string]any{"due_at": ""}, "due_at"},
		{map[string]any{"due_at": "tomorrow"}, "due_at"},
		{map[string]any{"check_by": "2h"}, "check_by"},
		{map[string]any{"repeat_every_seconds": -1}, "repeat_every_seconds"},
		{map[string]any{}, "updates"},
	} {
		req["update"] = tc.update
		refused(t, req, tc.field)
	}
	if after, _ := os.ReadFile(path); string(after) != string(before) {
		t.Errorf("refused updates changed the record:\n%s\n%s", before, after)
	}

	req["update"] = map[string]any{"needs_you": "", "source_link": "", "repeat_every_seconds": 0}
	resp, _ = call(t, req)
	if resp["ok"] != true {
		t.Fatalf("clearing was refused: %v", resp)
	}
}

// The tool's call must be one the bridge accepts back, under a new ID.
func TestBridgeReadArgsRoundTrips(t *testing.T) {
	srv := bridgeServer(t)
	defer srv.Close()
	req := baseReq(t, srv, "read_args")
	args := createFields(map[string]any{"kind": "due", "at": "2h", "repeat_seconds": 60})
	delete(args, "type")
	args["action"] = "create"
	req["args"] = args
	first, _ := call(t, req)
	second, _ := call(t, req)
	if first["ok"] != true || second["ok"] != true {
		t.Fatalf("refused: %v %v", first, second)
	}
	planned := first["call"].(map[string]any)
	id, other := planned["create"].(map[string]any)["id"], second["call"].(map[string]any)["create"].(map[string]any)["id"]
	if text, _ := id.(string); !strings.HasPrefix(text, "t") || id == other {
		t.Fatalf("ids %v and %v, want two different ones", id, other)
	}
	maps.Copy(req, planned)
	resp, _ := call(t, req)
	if resp["ok"] != true {
		t.Fatalf("the bridge refused its own call: %v", resp)
	}
	task := resp["task"].(map[string]any)
	if wake := task["wake"].(map[string]any); task["id"] != id || wake["due_at"] != "2026-12-24T14:00:00Z" {
		t.Fatalf("task: %v", task)
	}
}
