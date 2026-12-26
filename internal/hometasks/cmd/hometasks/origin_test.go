package main

import (
	"encoding/json"
	"fmt"
	"maps"
	"net/http/httptest"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
)

// ownersOrigin is a conversation of the task owner, as the gateway states it.
func ownersOrigin() map[string]any {
	return map[string]any{
		"platform": "discord", "profile": "work", "session_key": "key-1", "session_id": "session-1",
		"chat_id": "chat-1", "thread_id": "side-1", "user_id": "o1",
	}
}

// changed is a copy with other values; nil leaves a field out.
func changed(base map[string]any, extra map[string]any) map[string]any {
	base = maps.Clone(base)
	for key, value := range extra {
		if base[key] = value; value == nil {
			delete(base, key)
		}
	}
	return base
}

// tracked creates a task, with an origin in the envelope unless it is nil, and
// returns the envelope for further calls and the task.
func tracked(t *testing.T, srv *httptest.Server, origin map[string]any) (env, task map[string]any) {
	t.Helper()
	env = baseReq(t, srv, "create")
	req := changed(env, map[string]any{"create": createFields(map[string]any{"kind": "due", "due_at": "2026-12-25T09:00:00Z"})})
	if origin != nil {
		req["origin"] = origin
	}
	resp, code := call(t, req)
	if code != 0 || resp["ok"] != true {
		t.Fatalf("create: code=%d resp=%v", code, resp)
	}
	return env, resp["task"].(map[string]any)
}

func do(t *testing.T, env map[string]any, op string, fields map[string]any) map[string]any {
	t.Helper()
	resp, code := call(t, changed(changed(env, map[string]any{"op": op}), fields))
	if code != 0 || resp["ok"] != true {
		t.Fatalf("%s: code=%d resp=%v", op, code, resp)
	}
	return resp
}

// inThread is what the gateway learns about a thread, by default for a message
// of the task owner. It needs neither Discord nor the tasks channel for that.
func inThread(t *testing.T, env map[string]any, threadID any, fields map[string]any) map[string]any {
	t.Helper()
	ask := map[string]any{"home": env["home"], "thread_id": threadID, "profile": "work", "user_id": "o1"}
	found, _ := do(t, ask, "thread_task", fields)["found"].(map[string]any)
	return found
}

func editStore(t *testing.T, env map[string]any, change func(file, task map[string]any)) {
	t.Helper()
	path := filepath.Join(env["home"].(string), "home_server", "tasks.json")
	raw, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	var file map[string]any
	if err := json.Unmarshal(raw, &file); err != nil {
		t.Fatal(err)
	}
	change(file, file["tasks"].([]any)[0].(map[string]any))
	if raw, err = json.Marshal(file); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, raw, 0o600); err != nil {
		t.Fatal(err)
	}
}

func TestThreadLeadsBackToItsConversation(t *testing.T) {
	srv := bridgeServer(t)
	defer srv.Close()
	env, task := tracked(t, srv, ownersOrigin())
	ref := map[string]any{"ref": task["id"]}
	check := func(step string, request any) {
		t.Helper()
		found := inThread(t, env, task["thread_id"], nil)
		got, _ := found["task"].(map[string]any)
		if got["id"] != task["id"] || !reflect.DeepEqual(found["origin"], any(ownersOrigin())) {
			t.Fatalf("%s: want the task and its origin, got %v", step, found)
		}
		if !reflect.DeepEqual(found["request"], request) {
			t.Errorf("%s: request %v, want %v", step, found["request"], request)
		}
	}
	check("nothing asked", nil)
	// The gateway seeded the thread's session before any of these.
	do(t, env, "update", changed(ref, map[string]any{"update": map[string]any{
		"needs_you": "Which branch?", "needs_you_link": "https://example.com/pr/1", "needs_you_reply": "main or dev"}}))
	check("asked", map[string]any{"what": "Which branch?", "link": "https://example.com/pr/1", "reply": "main or dev"})
	do(t, env, "update", changed(ref, map[string]any{"update": map[string]any{"needs_you": "Which region?"}}))
	check("asked something else", map[string]any{"what": "Which region?", "reply": "your answer"})
	do(t, env, "update", changed(ref, map[string]any{"update": map[string]any{"needs_you": ""}}))
	check("answered", nil)
	do(t, env, "update", changed(ref, map[string]any{"update": map[string]any{"needs_you": "Which build?"}}))
	do(t, env, "finish", changed(ref, map[string]any{"result": "green"}))
	check("a reply reopens the thread of a finished task", nil)
}

func TestPassedCheckByTimeIsARequest(t *testing.T) {
	srv := bridgeServer(t)
	defer srv.Close()
	env, task := tracked(t, srv, nil)
	editStore(t, env, func(_, task map[string]any) {
		task["wake"] = map[string]any{"kind": "check_by", "check_by": "2026-12-24T11:00:00Z"}
		task["state"], task["check_by_pinged"], task["source_link"] = "needs_you", true, "https://example.com/case"
	})
	request, _ := inThread(t, env, task["thread_id"], nil)["request"].(map[string]any)
	if what, _ := request["what"].(string); !strings.Contains(what, "2026-12-24T11:00:00Z") ||
		request["link"] != "https://example.com/case" || request["reply"] == "" {
		t.Errorf("request %v", request)
	}
	for _, tc := range []struct {
		name   string
		change map[string]any
		asks   bool
	}{
		{"stalled work", map[string]any{"type": "working"}, true},
		{"closing", map[string]any{"pending_close": "done", "type": "waiting"}, false},
	} {
		editStore(t, env, func(_, task map[string]any) { maps.Copy(task, tc.change) })
		if found := inThread(t, env, task["thread_id"], nil); found["task"] == nil || (found["request"] != nil) != tc.asks {
			t.Errorf("%s: want the task, with a request = %v, got %v", tc.name, tc.asks, found)
		}
	}
}

func TestOnlyTheOwnerIsToldAboutTheTask(t *testing.T) {
	srv := bridgeServer(t)
	defer srv.Close()
	env, task := tracked(t, srv, ownersOrigin())
	for name, tc := range map[string]struct {
		thread any
		sender map[string]any
	}{
		"another participant": {task["thread_id"], map[string]any{"user_id": "o2"}},
		"unknown sender":      {task["thread_id"], map[string]any{"user_id": nil}},
		"another thread":      {"7", nil},
		"no thread":           {"", nil},
		"a task ID":           {task["id"], nil},
	} {
		if found := inThread(t, env, tc.thread, tc.sender); found != nil {
			t.Errorf("%s: told about %v", name, found)
		}
	}
	editStore(t, env, func(_, task map[string]any) { delete(task, "owner_id") })
	for _, user := range []any{"o1", "", nil} {
		if found := inThread(t, env, task["thread_id"], map[string]any{"user_id": user}); found != nil {
			t.Errorf("owner not known yet, sender %v: told about %v", user, found)
		}
	}
}

// Without a usable origin the task is still found, so its thread can go on in a
// session of its own.
func TestThreadWithoutUsableOrigin(t *testing.T) {
	srv := bridgeServer(t)
	defer srv.Close()
	origins := map[string]map[string]any{
		"none":                      nil,
		"cron job":                  {"session_id": "cron_1"},
		"subagent":                  changed(ownersOrigin(), map[string]any{"session_id": "child-1", "delegated": true}),
		"another person's session":  changed(ownersOrigin(), map[string]any{"user_id": "o2"}),
		"user ID of another system": changed(ownersOrigin(), map[string]any{"platform": "telegram"}),
	}
	for _, part := range []string{"platform", "profile", "session_key", "session_id", "chat_id", "user_id"} {
		origins["no "+part] = changed(ownersOrigin(), map[string]any{part: nil})
	}
	found := func(name string, env, task, sender map[string]any) {
		t.Helper()
		do(t, env, "update", map[string]any{"ref": task["id"], "update": map[string]any{"needs_you": "Which build?"}})
		got := inThread(t, env, task["thread_id"], sender)
		request, _ := got["request"].(map[string]any)
		if got["origin"] != nil || request["what"] != "Which build?" {
			t.Errorf("%s: want the request without an origin, got %v", name, got)
		}
	}
	for name, origin := range origins {
		env, task := tracked(t, srv, origin)
		found(name, env, task, nil)
	}
	env, task := tracked(t, srv, ownersOrigin())
	found("another profile", env, task, map[string]any{"profile": "home"})
	found("unknown profile", env, task, map[string]any{"profile": nil})
	editStore(t, env, func(file, _ map[string]any) { delete(file, "origins") })
	found("saved by an older build", env, task, nil)
}

func TestReplacedThreadKeepsItsConversation(t *testing.T) {
	srv := bridgeServer(t)
	defer srv.Close()
	env, task := tracked(t, srv, ownersOrigin())
	editStore(t, env, func(_, saved map[string]any) {
		saved["thread_id"], saved["display_key"] = "new-1", fmt.Sprint("repair:", task["thread_id"])
	})
	for _, thread := range []any{task["thread_id"], "new-1"} {
		if found := inThread(t, env, thread, nil); found["origin"] == nil {
			t.Errorf("thread %v: %v", thread, found)
		}
	}
}

func TestOriginIsNotAnArgument(t *testing.T) {
	srv := bridgeServer(t)
	defer srv.Close()
	env, task := tracked(t, srv, nil)
	create := createFields(map[string]any{"kind": "due", "due_at": "2026-12-25T09:00:00Z"})
	args := changed(create, map[string]any{"action": "create", "type": nil, "wake": map[string]any{"kind": "due", "at": "2h"}})
	for name, req := range map[string]map[string]any{
		"tool create":   {"op": "read_args", "args": changed(args, map[string]any{"origin": ownersOrigin()})},
		"tool update":   {"op": "read_args", "args": map[string]any{"action": "update", "task_id": task["id"], "updates": map[string]any{"origin": ownersOrigin()}}},
		"bridge create": {"op": "create", "create": changed(create, map[string]any{"origin": ownersOrigin()})},
		"bridge update": {"op": "update", "ref": task["id"], "update": map[string]any{"origin": ownersOrigin()}},
	} {
		t.Run(name, func(t *testing.T) { refused(t, changed(env, req), "origin") })
	}
	// Not even the envelope can give an existing task an origin.
	link := map[string]any{"title": "New", "source_link": "https://discord.com/channels/g1/chat-1"}
	do(t, env, "update", map[string]any{"ref": task["id"], "update": link, "origin": ownersOrigin()})
	if found := inThread(t, env, task["thread_id"], nil); found["task"] == nil || found["origin"] != nil {
		t.Errorf("an origin came from an update: %v", found)
	}
}

// What the tool hands to the model comes from these answers.
func TestAnswersAboutTasksLeaveTheOriginOut(t *testing.T) {
	srv := bridgeServer(t)
	defer srv.Close()
	env, task := tracked(t, srv, ownersOrigin())
	ref := map[string]any{"ref": task["id"]}
	for name, answer := range map[string]any{
		"create": task,
		"list":   do(t, env, "list", nil),
		"update": do(t, env, "update", changed(ref, map[string]any{"update": map[string]any{"title": "New"}})),
		"finish": do(t, env, "finish", changed(ref, map[string]any{"result": "green"})),
	} {
		if text := fmt.Sprint(answer); strings.Contains(text, "session-1") || strings.Contains(text, "key-1") {
			t.Errorf("%s: %s", name, text)
		}
	}
	if found := inThread(t, env, task["thread_id"], nil); found["origin"] == nil {
		t.Errorf("the origin was lost: %v", found)
	}
}
