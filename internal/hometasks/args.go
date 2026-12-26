package hometasks

import (
	"cmp"
	"encoding/json"
	"maps"
	"slices"
	"strings"
	"time"
)

// fields maps each name an object may use to where its value goes.
type fields map[string]any

func (f fields) names() string {
	return strings.Join(slices.Sorted(maps.Keys(f)), ", ")
}

// readFields stores a JSON object's values. It refuses unknown names, null,
// wrong types and blank text: a value that is silently ignored looks to the
// caller as if it had worked. A **string may be blank, because whoever reads
// it can still tell blank from absent.
func readFields(raw []byte, what string, into fields) error {
	var given map[string]json.RawMessage
	if json.Unmarshal(raw, &given) != nil || given == nil {
		return errf("%s must be an object; valid fields: %s", what, into.names())
	}
	for _, name := range slices.Sorted(maps.Keys(given)) {
		dest, known := into[name]
		if !known {
			return errf("%s does not take %s; valid fields: %s", what, name, into.names())
		}
		if string(given[name]) == "null" {
			return errf("%s: %s is null; leave it out or give it a value", what, name)
		}
		if err := json.Unmarshal(given[name], dest); err != nil {
			return errf("%s: bad %s: %v", what, name, err)
		}
		if text, ok := dest.(*string); ok {
			if *text = strings.TrimSpace(*text); *text == "" {
				return errf("%s: %s is blank", what, name)
			}
		}
	}
	return nil
}

// readVariant is readFields for an object whose key field says which others
// it may have.
func readVariant(raw []byte, what, key string, value *string, variants map[string]fields) error {
	var given map[string]json.RawMessage
	_ = json.Unmarshal(raw, &given)
	_ = json.Unmarshal(given[key], value)
	into, known := variants[*value]
	if !known {
		return errf("%s: unknown %s %q; use one of: %s", what, key, *value,
			strings.Join(slices.Sorted(maps.Keys(variants)), ", "))
	}
	into[key] = value
	return readFields(raw, what+" with "+key+" "+*value, into)
}

// ReadCreate reads a new task in the bridge's own terms. Fields that only
// setup and ticks may write, such as job_owned, are not accepted.
func ReadCreate(raw []byte) (CreateInput, error) {
	var in CreateInput
	var wake json.RawMessage
	err := readFields(raw, "create", fields{
		"id": &in.ID, "title": &in.Title, "type": &in.Type, "what": &in.What, "hear_back": &in.HearBack,
		"stop_condition": &in.StopCondition, "source_link": &in.SourceLink, "progress": &in.Progress,
		"owner_id": &in.OwnerID, "wake": &wake,
	})
	if err != nil || wake == nil {
		return in, err // ValidateCreate explains a missing wake
	}
	w := &in.Wake
	return in, readVariant(wake, "wake", "kind", &w.Kind, map[string]fields{
		WakeDue:         {"due_at": &w.DueAt, "repeat_every_seconds": &w.RepeatEverySeconds},
		WakeJob:         {"prompt": &w.Prompt, "schedule": &w.Schedule},
		WakeExistingJob: {"job_id": &w.JobID},
		WakeCheckBy:     {"check_by": &w.CheckBy},
	})
}

// ReadUpdate reads field edits. Unlike Update, it refuses an empty set.
func ReadUpdate(raw []byte) (UpdateInput, error) {
	var upd UpdateInput
	into := fields{
		"title": &upd.Title, "what": &upd.What, "hear_back": &upd.HearBack, "stop_condition": &upd.StopCondition,
		"source_link": &upd.SourceLink, "due_at": &upd.DueAt, "repeat_every_seconds": &upd.RepeatEverySeconds,
		"check_by": &upd.CheckBy, "progress": &upd.Progress, "needs_you": &upd.NeedsYou,
		"needs_you_link": &upd.NeedsYouLink, "needs_you_reply": &upd.NeedsYouReply,
	}
	err := readFields(raw, "updates", into)
	if err == nil && upd == (UpdateInput{}) {
		err = errf("updates is empty; valid fields: %s", into.names())
	}
	return upd, err
}

// Call is one use of the track_task tool, as the bridge request that does it.
type Call struct {
	Op            string       `json:"op"`
	Ref           string       `json:"ref,omitempty"`
	Create        *CreateInput `json:"create,omitempty"`
	Update        *UpdateInput `json:"update,omitempty"`
	Result        string       `json:"result,omitempty"`
	Reason        string       `json:"reason,omitempty"`
	IncludeClosed bool         `json:"include_closed,omitempty"`
}

// ReadArgs checks the track_task tool's arguments and turns them into a Call.
// Nothing is saved. jobPrompt is set when the call changes what a cron job of
// this feature is told, so that the cron store's own check can run on it first.
func ReadArgs(e *Env, raw []byte) (call *Call, jobPrompt string, err error) {
	call = &Call{}
	in := CreateInput{ID: NextID(), Type: TypeReminder}
	var wake, updates json.RawMessage
	var taskID, threadID string
	err = readVariant(raw, "track_task", "action", &call.Op, map[string]fields{
		"create": {
			"title": &in.Title, "task_type": &in.Type, "what": &in.What, "hear_back": &in.HearBack,
			"stop_condition": &in.StopCondition, "source_link": &in.SourceLink, "progress": &in.Progress, "wake": &wake,
		},
		"list":   {"include_closed": &call.IncludeClosed},
		"update": {"task_id": &taskID, "thread_id": &threadID, "updates": &updates},
		"finish": {"task_id": &taskID, "thread_id": &threadID, "result": &call.Result},
		"drop":   {"task_id": &taskID, "thread_id": &threadID, "reason": &call.Reason},
	})
	if err != nil || call.Op == "list" {
		return call, "", err
	}
	if call.Op == "create" {
		call.Create = &in
		if wake != nil {
			if err := e.readToolWake(wake, &in.Wake); err != nil {
				return nil, "", err
			}
		}
		if err := ValidateCreate(in); err != nil {
			return nil, "", err
		}
		if in.Wake.Kind == WakeJob {
			task := in.task()
			jobPrompt = task.jobPrompt(e.GuildID)
		}
		return call, jobPrompt, nil
	}
	if call.Op == "update" {
		upd, err := ReadUpdate(updates)
		if err != nil {
			return nil, "", err
		}
		call.Update = &upd
	} else if call.Result == "" && call.Reason == "" {
		return nil, "", errf("%s needs a %s", call.Op, map[string]string{"finish": "result", "drop": "reason"}[call.Op])
	}
	call.Ref = cmp.Or(taskID, threadID)
	if call.Ref == "" {
		return nil, "", errf("%s needs a task_id or thread_id", call.Op)
	}
	err = WithStore(e.Home, func(s *Store) (bool, error) {
		t := s.ResolveTask(call.Ref)
		if threadID != "" && t != s.ResolveTask(threadID) {
			return false, errf("task_id %s and thread_id %s are not the same task; give one of them", taskID, threadID)
		}
		if t == nil {
			return false, nil // the call itself says so
		}
		call.Ref = t.ID // a call may replace the thread, and its caller still has to find the task
		if call.Update != nil && t.Wake.Kind == WakeJob {
			proposed := *t
			if err := proposed.edit(*call.Update); err != nil {
				return false, err
			}
			if after := proposed.jobPrompt(e.GuildID); after != t.jobPrompt(e.GuildID) {
				jobPrompt = after
			}
		}
		return false, nil
	})
	return call, jobPrompt, err
}

// readToolWake reads the tool's wake, whose times may be relative.
func (e *Env) readToolWake(raw []byte, w *Wake) error {
	var at string
	err := readVariant(raw, "wake", "kind", &w.Kind, map[string]fields{
		WakeDue:         {"at": &at, "repeat_seconds": &w.RepeatEverySeconds},
		WakeJob:         {"prompt": &w.Prompt, "schedule": &w.Schedule},
		WakeExistingJob: {"job_id": &w.JobID},
		WakeCheckBy:     {"at": &at},
	})
	if err != nil {
		return err
	}
	if w.Kind == WakeJob && (w.Prompt == "" || w.Schedule == "") {
		return errf("wake with kind job needs a prompt and a schedule")
	}
	if w.Kind != WakeDue && w.Kind != WakeCheckBy {
		return nil
	}
	when, err := ParseDueTime(at, e.now())
	if err != nil {
		return errf("wake with kind %s: at: %v", w.Kind, err)
	}
	at = when.UTC().Format(time.RFC3339Nano)
	if w.Kind == WakeDue {
		w.DueAt = at
	} else {
		w.CheckBy = at
	}
	return nil
}
