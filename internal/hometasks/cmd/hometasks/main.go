// Command hometasks is the stdio bridge between plugins/home_server/tasks.py
// and the hometasks package: one JSON request on stdin → one JSON response
// on stdout. The Discord bot token travels inside the request — never argv,
// and errors are written so the token is never logged.
//
// Ops: read_args, create, link_job, watchers, watcher_error, activated,
// job_prompts, removals, removed, unregistered, registered, list, thread_task,
// update, finish, drop, tick. Exit codes: 0 — response delivered (check "ok"
// for business failures); 2 — malformed request.
package main

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"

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

	Channel hometasks.ChannelMeta `json:"channel,omitempty"`

	// Who is calling. These come from the gateway, never from the model.
	Origin  *hometasks.Origin `json:"origin,omitempty"`
	UserID  string            `json:"user_id,omitempty"`
	Profile string            `json:"profile,omitempty"`

	Args          json.RawMessage               `json:"args,omitempty"` // the track_task tool's own arguments
	TaskID        string                        `json:"task_id,omitempty"`
	ThreadID      string                        `json:"thread_id,omitempty"`
	Ref           string                        `json:"ref,omitempty"` // task id OR thread id
	Create        json.RawMessage               `json:"create,omitempty"`
	Update        json.RawMessage               `json:"update,omitempty"`
	Result        string                        `json:"result,omitempty"`
	Reason        string                        `json:"reason,omitempty"`
	IncludeClosed bool                          `json:"include_closed,omitempty"`
	LinkJobID     string                        `json:"link_job_id,omitempty"`
	CheckedAt     string                        `json:"checked_at,omitempty"`
	Removal       hometasks.Removal             `json:"removal,omitempty"`
	Jobs          map[string]hometasks.JobFacts `json:"jobs,omitempty"`
	Prompts       map[string]string             `json:"prompts,omitempty"` // by cron job id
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
		GuildID: r.GuildID, OwnerID: r.OwnerID, Channel: r.Channel, Origin: r.Origin, Profile: r.Profile,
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
	case "read_args", "create", "link_job", "watchers", "watcher_error", "activated", "job_prompts", "removals", "removed",
		"unregistered", "registered", "list", "thread_task", "update", "finish", "drop", "tick":
	default:
		return nil, fmt.Errorf("hometasks: unknown op %q", req.Op)
	}
	env, err := req.env()
	if err != nil {
		return nil, err
	}
	switch req.Op {
	case "read_args":
		call, prompt, err := hometasks.ReadArgs(env, req.Args)
		return map[string]any{"ok": true, "call": call, "job_prompt": prompt}, err
	case "create":
		return create(env, req.Create)
	case "removals":
		pending, err := hometasks.Removals(env, req.TaskID)
		return map[string]any{"ok": true, "pending": pending}, err
	case "removed":
		return map[string]any{"ok": true}, hometasks.Removed(env, req.Removal)
	case "unregistered":
		threads, err := hometasks.Unregistered(env)
		return map[string]any{"ok": true, "threads": threads}, err
	case "registered":
		return map[string]any{"ok": true}, hometasks.Registered(env, req.TaskID, req.ThreadID)
	case "watchers":
		work, err := hometasks.Watchers(env, req.TaskID)
		return map[string]any{"ok": true, "work": work}, err
	case "watcher_error":
		return map[string]any{"ok": true}, hometasks.WatcherError(env, req.TaskID, req.Reason)
	case "activated":
		return map[string]any{"ok": true}, hometasks.Activated(env, req.TaskID, req.LinkJobID, req.CheckedAt)
	case "job_prompts":
		work, edited, err := hometasks.JobPrompts(env, req.Prompts)
		return map[string]any{"ok": true, "work": work, "edited": edited}, err
	case "link_job":
		task, err := hometasks.LinkJob(env, req.TaskID, req.LinkJobID)
		if err != nil {
			return nil, err
		}
		return map[string]any{"ok": true, "task": task}, nil
	case "list":
		tasks, err := hometasks.List(env, req.IncludeClosed)
		if err != nil {
			return nil, err
		}
		return map[string]any{"ok": true, "tasks": tasks}, nil
	case "thread_task":
		found, err := hometasks.ThreadTask(env, req.ThreadID, req.UserID, req.Profile)
		return map[string]any{"ok": true, "found": found}, err
	case "update":
		upd, err := hometasks.ReadUpdate(req.Update)
		if err != nil {
			return nil, err
		}
		task, err := hometasks.Update(env, req.Ref, upd)
		if task == nil {
			return nil, err
		}
		return saved(map[string]any{"task": task}, err), nil
	case "finish", "drop":
		var res *hometasks.CloseResult
		var err error
		if req.Op == "drop" {
			res, err = hometasks.Drop(env, req.Ref, req.Reason)
		} else {
			res, err = hometasks.Finish(env, req.Ref, req.Result)
		}
		if res == nil {
			return nil, err
		}
		return saved(map[string]any{"task": res.Task, "thread_url": res.ThreadURL,
			"remove_job_id": res.RemoveJobID, "retarget": res.Retarget, "already_done": res.AlreadyDone}, err), nil
	case "tick":
		res, err := hometasks.Tick(env, req.Jobs)
		if err != nil {
			return nil, err
		}
		return map[string]any{"ok": true, "actions": res.Actions,
			"retarget": res.Retarget, "errors": res.Errors}, nil
	}
	return nil, fmt.Errorf("hometasks: unhandled op %q", req.Op)
}

func create(env *hometasks.Env, raw []byte) (map[string]any, error) {
	in, err := hometasks.ReadCreate(raw)
	if err != nil {
		return nil, err
	}
	res, err := hometasks.Create(env, in)
	if res == nil {
		return nil, err
	}
	return saved(map[string]any{"task": res.Task, "thread_url": res.ThreadURL}, err), nil
}

// saved answers for a change that is in the store. err is what the next check
// still has to complete, so the caller must not read it as a refusal.
func saved(answer map[string]any, err error) map[string]any {
	answer["ok"] = true
	if err != nil {
		answer["pending"] = err.Error()
	}
	return answer
}
