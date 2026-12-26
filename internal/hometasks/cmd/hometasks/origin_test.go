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
	if origin == nil {
		return trackedBy(t, srv, nil)
	}
	return trackedBy(t, srv, map[string]any{"origin": origin})
}

// trackedBy does so for any caller, given by the fields it adds to the envelope.
func trackedBy(t *testing.T, srv *httptest.Server, caller map[string]any) (env, task map[string]any) {
	t.Helper()
	env = baseReq(t, srv, "create")
	req := changed(env, map[string]any{"create": createFields(map[string]any{"kind": "due", "due_at": "2026-12-25T09:00:00Z"})})
	resp, code := call(t, changed(req, caller))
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
	editStore(t, env, func(file, _ map[string]any) { delete(file, "origins") })
	found("saved by an older build", env, task, nil)
	found("saved by an older build, any profile", env, task, map[string]any{"profile": "home"})
	if told := inThread(t, env, task["thread_id"], map[string]any{"user_id": "o2"}); told != nil {
		t.Errorf("saved by an older build: told another person about %v", told)
	}
}

// A task belongs to the profile that created it, whether or not a reply could
// go back to the conversation.
func TestAnotherProfileIsNotToldAboutTheTask(t *testing.T) {
	srv := bridgeServer(t)
	defer srv.Close()
	origin := func(extra map[string]any) map[string]any { return changed(ownersOrigin(), extra) }
	for name, tc := range map[string]struct {
		caller    map[string]any
		leadsBack bool
	}{
		"conversation":                  {map[string]any{"origin": origin(nil)}, true},
		"conversation, profile stated":  {map[string]any{"profile": "work", "origin": origin(nil)}, true},
		"cron job":                      {map[string]any{"profile": "work"}, false},
		"cron job with a session":       {map[string]any{"profile": "work", "origin": map[string]any{"session_id": "cron_1"}}, false},
		"cron job, profile in origin":   {map[string]any{"origin": map[string]any{"session_id": "cron_1", "profile": "work"}}, false},
		"subagent":                      {map[string]any{"origin": origin(map[string]any{"delegated": true})}, false},
		"another person's session":      {map[string]any{"origin": origin(map[string]any{"user_id": "o2"})}, false},
		"another system":                {map[string]any{"origin": origin(map[string]any{"platform": "telegram"})}, false},
		"origin of a different profile": {map[string]any{"profile": "work", "origin": origin(map[string]any{"profile": "play"})}, false},
	} {
		env, task := trackedBy(t, srv, tc.caller)
		do(t, env, "update", map[string]any{"ref": task["id"], "update": map[string]any{"needs_you": "Which build?"}})
		for _, profile := range []any{"home", "play", "", nil} {
			if told := inThread(t, env, task["thread_id"], map[string]any{"profile": profile}); told != nil {
				t.Errorf("%s: told profile %v about %v", name, profile, told)
			}
		}
		own := inThread(t, env, task["thread_id"], nil)
		if own["task"] == nil || own["request"] == nil || (own["origin"] != nil) != tc.leadsBack {
			t.Errorf("%s: want the task and its request, with an origin = %v, got %v", name, tc.leadsBack, own)
		}
		if told := inThread(t, env, task["thread_id"], map[string]any{"user_id": "o2"}); told != nil {
			t.Errorf("%s: told another person about %v", name, told)
		}
	}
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
	for name, req := range map[string]func(field map[string]any) map[string]any{
		"tool create": func(field map[string]any) map[string]any {
			return map[string]any{"op": "read_args", "args": changed(args, field)}
		},
		"tool update": func(field map[string]any) map[string]any {
			return map[string]any{"op": "read_args", "args": map[string]any{"action": "update", "task_id": task["id"], "updates": field}}
		},
		"bridge create": func(field map[string]any) map[string]any {
			return map[string]any{"op": "create", "create": changed(create, field)}
		},
		"bridge update": func(field map[string]any) map[string]any {
			return map[string]any{"op": "update", "ref": task["id"], "update": field}
		},
	} {
		for field, value := range map[string]any{"origin": ownersOrigin(), "profile": "work"} {
			t.Run(name+" "+field, func(t *testing.T) { refused(t, changed(env, req(map[string]any{field: value})), field) })
		}
	}
	// Not even the envelope can give an existing task an origin or a profile.
	link := map[string]any{"title": "New", "source_link": "https://discord.com/channels/g1/chat-1"}
	do(t, env, "update", map[string]any{"ref": task["id"], "update": link, "origin": ownersOrigin(), "profile": "home"})
	if found := inThread(t, env, task["thread_id"], nil); found["task"] == nil || found["origin"] != nil {
		t.Errorf("an origin came from an update: %v", found)
	}
}

// What the tool hands to the model comes from these answers.
func TestAnswersAboutTasksLeaveTheOriginOut(t *testing.T) {
	srv := bridgeServer(t)
	defer srv.Close()
	const profile = "profile-1"
	origin := changed(ownersOrigin(), map[string]any{"profile": profile})
	for caller, envelope := range map[string]map[string]any{
		"conversation": {"origin": origin},
		"cron job":     {"profile": profile},
	} {
		env, task := trackedBy(t, srv, envelope)
		ref := map[string]any{"ref": task["id"]}
		for name, answer := range map[string]any{
			"create": task,
			"list":   do(t, env, "list", nil),
			"update": do(t, env, "update", changed(ref, map[string]any{"update": map[string]any{"title": "New"}})),
			"finish": do(t, env, "finish", changed(ref, map[string]any{"result": "green"})),
			"drop":   do(t, env, "drop", changed(ref, map[string]any{"reason": "again"})),
		} {
			for _, private := range []string{"session-1", "key-1", profile} {
				if text := fmt.Sprint(answer); strings.Contains(text, private) {
					t.Errorf("%s, %s: %q in %s", caller, name, private, text)
				}
			}
		}
		found := inThread(t, env, task["thread_id"], map[string]any{"profile": profile})
		if found["task"] == nil || (found["origin"] != nil) != (caller == "conversation") {
			t.Errorf("%s: found %v", caller, found)
		}
	}
}
