// Command hometasks is the stdio bridge between plugins/home_server/tasks.py
// and the hometasks package: one JSON request on stdin → one JSON response
// on stdout. The Discord bot token travels inside the request — never argv,
// and errors are written so the token is never logged.
//
// Ops: next_id, create, link_job, job_prompt, list, update, finish, drop,
// tick. Exit codes: 0 — response delivered (check "ok" for business
// failures); 2 — malformed request.
package main

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"time"

	"github.com/QuixThe2nd/hermes-ide/internal/hometasks"
)

// request is the union of every op's parameters; ops read only their own.
type request struct {
	Op      string `json:"op"`
	Home    string `json:"home"`
	Token   string `json:"token"`
	APIBase string `json:"api_base,omitempty"`
	GuildID string `json:"guild_id,omitempty"`
	OwnerID string `json:"owner_id,omitempty"`
	Now     string `json:"now,omitempty"` // RFC3339 override (tests)
	At      string `json:"at,omitempty"`

	Channel hometasks.ChannelMeta `json:"channel,omitempty"`

	TaskID          string                        `json:"task_id,omitempty"`
	Ref             string                        `json:"ref,omitempty"` // task id OR thread id
	Create          *hometasks.CreateInput        `json:"create,omitempty"`
	Update          *hometasks.UpdateInput        `json:"update,omitempty"`
	Result          string                        `json:"result,omitempty"`
	Reason          string                        `json:"reason,omitempty"`
	IncludeClosed   bool                          `json:"include_closed,omitempty"`
	LinkJobID       string                        `json:"link_job_id,omitempty"`
	Removal         hometasks.Removal             `json:"removal,omitempty"`
	JobInstructions string                        `json:"job_instructions,omitempty"`
	Jobs            map[string]hometasks.JobFacts `json:"jobs,omitempty"`
}

func main() {
	os.Exit(run(os.Stdin, os.Stdout, os.Stderr))
}

func run(stdin io.Reader, stdout, stderr io.Writer) int {
	raw, err := io.ReadAll(stdin)
	if err != nil {
		fmt.Fprintf(stderr, "hometasks: reading stdin: %v\n", err)
		return 2
	}
	var req request
	if err := json.Unmarshal(raw, &req); err != nil {
		fmt.Fprintf(stderr, "hometasks: parsing request: %v\n", err)
		return 2
	}
	resp, err := dispatch(&req)
	if err != nil {
		code := "error"
		var corrupt *hometasks.CorruptError
		if errors.As(err, &corrupt) {
			code = "corrupt_store"
		}
		resp = map[string]any{"ok": false, "error": err.Error(), "code": code}
	}
	out, err := json.Marshal(resp)
	if err != nil {
		fmt.Fprintf(stderr, "hometasks: encoding response: %v\n", err)
		return 2
	}
	if _, err := stdout.Write(append(out, '\n')); err != nil {
		fmt.Fprintf(stderr, "hometasks: writing response: %v\n", err)
		return 2
	}
	return 0
}

func (r *request) env() (*hometasks.Env, error) {
	env := &hometasks.Env{
		Home: r.Home, Token: r.Token, APIBase: r.APIBase,
		GuildID: r.GuildID, OwnerID: r.OwnerID, Channel: r.Channel,
	}
	if r.Now != "" {
		parsed, err := hometasks.ParseTime(r.Now)
		if err != nil {
			return nil, fmt.Errorf("hometasks: bad now %q", r.Now)
		}
		env.Now = parsed
	}
	return env, nil
}

func dispatch(req *request) (map[string]any, error) {
	switch req.Op {
	case "next_id":
		return map[string]any{"ok": true, "id": hometasks.NextID()}, nil
	case "parse_time", "create", "link_job", "job_prompt", "watchers", "watcher_error", "activated", "removals", "removed", "list", "update", "finish", "drop", "tick":
	default:
		return nil, fmt.Errorf("hometasks: unknown op %q", req.Op)
	}
	env, err := req.env()
	if err != nil {
		return nil, err
	}
	switch req.Op {
	case "parse_time":
		now := env.Now
		if now.IsZero() {
			now = time.Now()
		}
		at, err := hometasks.ParseDueTime(req.At, now)
		if err != nil {
			return nil, err
		}
		return map[string]any{"ok": true, "at": at.UTC().Format(time.RFC3339Nano)}, nil
	case "create":
		if req.Create == nil {
			return nil, fmt.Errorf("hometasks: create needs a create object")
		}
		res, err := hometasks.Create(env, *req.Create)
		if err != nil {
			if res != nil {
				return map[string]any{"ok": true, "task": res.Task, "pending": err.Error()}, nil
			}
			return nil, err
		}
		return map[string]any{"ok": true, "task": res.Task,
			"thread_url": res.ThreadURL, "opening_text": res.OpeningText}, nil
	case "removals":
		pending, err := hometasks.Removals(env, req.TaskID)
		return map[string]any{"ok": true, "pending": pending}, err
	case "removed":
		return map[string]any{"ok": true}, hometasks.Removed(env, req.Removal)
	case "watchers":
		work, err := hometasks.Watchers(env, req.TaskID)
		return map[string]any{"ok": true, "work": work}, err
	case "watcher_error":
		return map[string]any{"ok": true}, hometasks.WatcherError(env, req.TaskID, req.Reason)
	case "activated":
		return map[string]any{"ok": true}, hometasks.Activated(env, req.TaskID, req.LinkJobID)
	case "link_job":
		task, err := hometasks.LinkJob(env, req.TaskID, req.LinkJobID)
		if err != nil {
			return nil, err
		}
		return map[string]any{"ok": true, "task": task}, nil
	case "job_prompt":
		return jobPrompt(env, req.TaskID, req.JobInstructions)
	case "list":
		tasks, err := hometasks.List(env, req.IncludeClosed)
		if err != nil {
			return nil, err
		}
		return map[string]any{"ok": true, "tasks": tasks}, nil
	case "update":
		if req.Update == nil {
			return nil, fmt.Errorf("hometasks: update needs an update object")
		}
		task, err := hometasks.Update(env, req.Ref, *req.Update)
		if err != nil {
			return nil, err
		}
		return map[string]any{"ok": true, "task": task}, nil
	case "finish", "drop":
		var res *hometasks.CloseResult
		var err error
		if req.Op == "drop" {
			res, err = hometasks.Drop(env, req.Ref, req.Reason)
		} else {
			res, err = hometasks.Finish(env, req.Ref, req.Result)
		}
		if err != nil {
			return nil, err
		}
		return map[string]any{"ok": true, "task": res.Task, "thread_url": res.ThreadURL,
			"remove_job_id": res.RemoveJobID, "already_done": res.AlreadyDone}, nil
	case "tick":
		res, err := hometasks.Tick(env, req.Jobs)
		if err != nil {
			return nil, err
		}
		return map[string]any{"ok": true, "actions": res.Actions,
			"retarget": res.Retarget,
			"errors":   res.Errors, "new_threads": res.NewThreads}, nil
	}
	return nil, fmt.Errorf("hometasks: unhandled op %q", req.Op)
}

func jobPrompt(env *hometasks.Env, taskID, instructions string) (map[string]any, error) {
	tasks, err := hometasks.List(env, true)
	if err != nil {
		return nil, err
	}
	for i := range tasks {
		if tasks[i].ID == taskID {
			t := &tasks[i]
			return map[string]any{"ok": true, "prompt": hometasks.JobPrompt(
				t, hometasks.ThreadURL(env.GuildID, t.ThreadID), instructions)}, nil
		}
	}
	return nil, fmt.Errorf("hometasks: no task %q", taskID)
}
