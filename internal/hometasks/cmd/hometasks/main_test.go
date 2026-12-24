package main

import (
	"bytes"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// mkdirStoreCorrupt plants a malformed store so the bridge must report
// code=corrupt_store and preserve the file.
func mkdirStoreCorrupt(home string) error {
	dir := filepath.Join(home, "home_server")
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return err
	}
	return os.WriteFile(filepath.Join(dir, "tasks.json"), []byte("{bad"), 0o600)
}

// bridgeServer is a minimal fake Discord for bridge-level tests: it accepts
// forum thread creation and message posts, everything else 404s.
func bridgeServer(t *testing.T) *httptest.Server {
	t.Helper()
	var threads int
	return httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch {
		case r.Method == "GET" && strings.Contains(r.URL.Path, "/threads/active"):
			_, _ = w.Write([]byte(`{"threads": []}`))
		case r.Method == "POST" && strings.HasSuffix(r.URL.Path, "/threads"):
			threads++
			id := strings.Repeat("9", 17) + string(rune('0'+threads))
			_, _ = w.Write([]byte(`{"id":"` + id + `","name":"x","type":11,"parent_id":"c1","message":{"id":"` + id + `9"}}`))
		case r.Method == "POST" && strings.HasSuffix(r.URL.Path, "/messages"):
			_, _ = w.Write([]byte(`{"id":"m1"}`))
		case r.Method == "GET" && strings.Contains(r.URL.Path, "/messages"):
			_, _ = w.Write([]byte(`[]`))
		case r.Method == "PATCH":
			_, _ = w.Write([]byte(`{}`))
		default:
			w.WriteHeader(404)
			_, _ = w.Write([]byte(`{"message":"unknown"}`))
		}
	}))
}

func call(t *testing.T, req map[string]any) (map[string]any, int) {
	t.Helper()
	raw, err := json.Marshal(req)
	if err != nil {
		t.Fatal(err)
	}
	var out, errBuf bytes.Buffer
	code := run(bytes.NewReader(raw), &out, &errBuf)
	var resp map[string]any
	if out.Len() > 0 {
		if err := json.Unmarshal(out.Bytes(), &resp); err != nil {
			t.Fatalf("response not JSON: %q", out.String())
		}
	}
	return resp, code
}

func baseReq(t *testing.T, srv *httptest.Server, op string) map[string]any {
	t.Helper()
	return map[string]any{
		"op": op, "home": t.TempDir(), "token": "tok",
		"api_base": srv.URL, "guild_id": "g1", "owner_id": "o1",
		"now": "2026-12-24T12:00:00Z",
		"channel": map[string]any{"id": "c1", "kind": 15,
			"tags": map[string]string{"Reminder": "tag-rem"}},
	}
}

func TestBridgeNextID(t *testing.T) {
	resp, code := call(t, map[string]any{"op": "next_id"})
	if code != 0 || resp["ok"] != true {
		t.Fatalf("next_id: code=%d resp=%v", code, resp)
	}
	if id, _ := resp["id"].(string); !strings.HasPrefix(id, "t") {
		t.Fatalf("id: %v", resp["id"])
	}
}

func TestBridgeMalformed(t *testing.T) {
	var out, errBuf bytes.Buffer
	code := run(strings.NewReader("{nope"), &out, &errBuf)
	if code != 2 {
		t.Fatalf("malformed request must exit 2, got %d", code)
	}
	if out.Len() != 0 {
		t.Fatal("malformed request must not emit a response body")
	}
}

func TestBridgeUnknownOp(t *testing.T) {
	resp, code := call(t, map[string]any{"op": "explode"})
	if code != 0 || resp["ok"] != false {
		t.Fatalf("unknown op: code=%d resp=%v", code, resp)
	}
}

func TestBridgeCreateThenFinish(t *testing.T) {
	srv := bridgeServer(t)
	defer srv.Close()
	req := baseReq(t, srv, "create")
	req["create"] = map[string]any{
		"title": "Build watch", "type": "reminder",
		"what": "nightly build", "hear_back": "build result",
		"stop_condition": "build reported",
		"wake":           map[string]any{"kind": "due", "due_at": "2026-12-25T09:00:00Z"},
	}
	resp, code := call(t, req)
	if code != 0 || resp["ok"] != true {
		t.Fatalf("create: code=%d resp=%v", code, resp)
	}
	task := resp["task"].(map[string]any)
	if task["state"] != "open" || task["thread_id"] == "" {
		t.Fatalf("task: %v", task)
	}

	fin := baseReq(t, srv, "finish")
	fin["home"] = req["home"]
	fin["task_id"] = task["id"]
	fin["ref"] = task["id"]
	fin["result"] = "green"
	resp, code = call(t, fin)
	if code != 0 || resp["ok"] != true {
		t.Fatalf("finish: code=%d resp=%v", code, resp)
	}
	if resp["task"].(map[string]any)["state"] != "done" {
		t.Fatalf("finish state: %v", resp["task"])
	}
}

func TestBridgeDropDoesNotFinishFirst(t *testing.T) {
	srv := bridgeServer(t)
	defer srv.Close()
	req := baseReq(t, srv, "create")
	req["create"] = map[string]any{
		"title": "Build watch", "type": "reminder",
		"what": "nightly build", "hear_back": "build result",
		"stop_condition": "build reported",
		"wake":           map[string]any{"kind": "due", "due_at": "2026-12-25T09:00:00Z"},
	}
	resp, code := call(t, req)
	if code != 0 || resp["ok"] != true {
		t.Fatalf("create: code=%d resp=%v", code, resp)
	}
	task := resp["task"].(map[string]any)

	// Regression: the finish/drop dispatch once ran Finish before Drop, so a
	// compensating drop left the task "done" and posted a finish message.
	drop := baseReq(t, srv, "drop")
	drop["home"] = req["home"]
	drop["ref"] = task["id"]
	drop["reason"] = "cron job creation failed"
	resp, code = call(t, drop)
	if code != 0 || resp["ok"] != true {
		t.Fatalf("drop: code=%d resp=%v", code, resp)
	}
	if got := resp["task"].(map[string]any)["state"]; got != "dropped" {
		t.Fatalf("drop must leave the task dropped, got %v", got)
	}
}

func TestBridgeCreateRefusesWakeless(t *testing.T) {
	srv := bridgeServer(t)
	defer srv.Close()
	req := baseReq(t, srv, "create")
	req["create"] = map[string]any{
		"title": "x", "type": "reminder", "what": "w",
		"hear_back": "h", "stop_condition": "s",
	}
	resp, code := call(t, req)
	if code != 0 || resp["ok"] != false {
		t.Fatalf("wakeless create must fail: code=%d resp=%v", code, resp)
	}
}

func TestBridgeCorruptStoreCode(t *testing.T) {
	srv := bridgeServer(t)
	defer srv.Close()
	req := baseReq(t, srv, "list")
	home := req["home"].(string)
	if err := mkdirStoreCorrupt(home); err != nil {
		t.Fatal(err)
	}
	resp, code := call(t, req)
	if code != 0 || resp["ok"] != false {
		t.Fatalf("corrupt store: code=%d resp=%v", code, resp)
	}
	if resp["code"] != "corrupt_store" {
		t.Fatalf("corrupt store must be coded, got %v", resp["code"])
	}
}
