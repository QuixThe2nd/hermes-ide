package hometasks

import (
	"errors"
	"reflect"
	"slices"
	"strings"
)

// WatcherWork is re-read under the cron lock. The unique pause reason lets
// a new process find a job saved just before a crash without trusting names.
type WatcherWork struct {
	TaskID      string `json:"task_id"`
	JobID       string `json:"job_id"`
	PauseReason string `json:"pause_reason"`
	Prompt      string `json:"prompt"`
	Schedule    string `json:"schedule"`
	Delivery    string `json:"delivery"`
}

// jobPrompt is what the task's cron job is told. ReadArgs composes it too, so
// that what the cron store would refuse is refused before anything is saved.
func (t *Task) jobPrompt(guildID string) string {
	return JobPrompt(t, ThreadURL(guildID, t.ThreadID), t.Wake.Prompt)
}

func (t *Task) promptKey(prompt string) string {
	return ActionNonce(t.ID, "prompt:"+prompt)
}

func Watchers(e *Env, taskID string) ([]WatcherWork, error) {
	var work []WatcherWork
	err := WithStore(e.Home, func(s *Store) (bool, error) {
		changed := false
		for i := range s.Tasks {
			t := &s.Tasks[i]
			if taskID != "" && t.ID != taskID {
				continue
			}
			w := &t.Wake
			if w.Kind != WakeJob || w.SetupKey == "" || !t.Open() || t.PendingClose != "" || !displayComplete(t) || t.State == StateCreating {
				continue
			}
			prompt := t.jobPrompt(e.GuildID)
			if key := t.promptKey(prompt); w.JobID == "" && !slices.Contains(w.PromptKeys, key) {
				w.PromptKeys = append(w.PromptKeys, key)
				changed = true
			}
			work = append(work, WatcherWork{
				TaskID: t.ID, JobID: w.JobID, PauseReason: "Awaiting task link: " + w.SetupKey,
				Prompt: prompt, Schedule: w.Schedule,
				Delivery: t.address(),
			})
		}
		return changed, nil
	})
	return work, err
}

// PromptWork is the new text of a cron job whose task has changed.
type PromptWork struct {
	TaskID string `json:"task_id"`
	JobID  string `json:"job_id"`
	Prompt string `json:"prompt"`
}

// JobPrompts compares what the cron jobs are told, by job ID, with what their
// tasks say now. Jobs in edited keep a prompt this feature did not write. It
// runs under the cron store's lock, so it must not call Discord; the next tick
// shows an edited prompt.
func JobPrompts(e *Env, prompts map[string]string) (work []PromptWork, edited []string, err error) {
	err = WithStore(e.Home, func(s *Store) (bool, error) {
		changed := false
		for i := range s.Tasks {
			t := &s.Tasks[i]
			w := &t.Wake
			held, given := prompts[w.JobID]
			if !given || !w.JobOwned || w.SetupKey != "" || !t.Open() || t.PendingClose != "" || !displayComplete(t) {
				continue
			}
			before := *w
			if prompt := t.follow(held, e.GuildID); prompt != "" {
				work = append(work, PromptWork{TaskID: t.ID, JobID: w.JobID, Prompt: prompt})
			}
			if w.PromptEdited {
				edited = append(edited, w.JobID)
			}
			changed = changed || !reflect.DeepEqual(before, *w)
		}
		return changed, nil
	})
	return work, edited, err
}

// follow returns the prompt that has to replace the one the job holds, or ""
// to leave it alone.
func (t *Task) follow(held, guildID string) string {
	w := &t.Wake
	if len(w.PromptKeys) == 0 {
		t.adoptPrompt(held, guildID)
	}
	want := t.jobPrompt(guildID)
	w.PromptEdited = held != want && !slices.Contains(w.PromptKeys, t.promptKey(held))
	if w.PromptEdited {
		return ""
	}
	w.PromptKeys = []string{t.promptKey(held)}
	if held == want {
		return ""
	}
	w.PromptKeys = append(w.PromptKeys, t.promptKey(want))
	return want
}

// adoptPrompt recognises the job of an older build, which kept neither the
// instructions nor a key and did not say what the user hears back. A prompt
// that does not match the task may have been edited by hand.
func (t *Task) adoptPrompt(held, guildID string) {
	_, rest, _ := strings.Cut(held, "\nWatcher instructions: ")
	instructions, _, _ := strings.Cut(rest, "\n\nRules for this run:\n")
	older := *t
	older.Wake.Prompt = instructions
	if strings.Replace(older.jobPrompt(guildID), "What the user hears back: "+t.HearBack+"\n", "", 1) == held {
		t.Wake.Prompt, t.Wake.PromptKeys = instructions, []string{t.promptKey(held)}
	}
}

const faultSetup = "job_setup"

// Setup can finish in another process before a queued error is reported.
func WatcherError(e *Env, taskID, reason string) error {
	t := e.reloadTask(taskID)
	if t == nil || t.Wake.SetupKey == "" {
		return nil
	}
	err := e.observeFaults(t, []Fault{faultOf(faultSetup, reason)}, JobFacts{}, &TickResult{})
	return errors.Join(err, e.syncDisplay(taskID))
}

// Activated runs under the cron store's lock, so it must not call Discord.
// The next tick shows the recovery. at is the cron store's time; facts read
// before it still have the job paused.
func Activated(e *Env, taskID, jobID, at string) error {
	return WithStore(e.Home, func(s *Store) (bool, error) {
		t := s.FindByID(taskID)
		if t == nil || t.Wake.Kind != WakeJob || !t.Wake.JobOwned || t.Wake.JobID != jobID {
			return false, errf("watcher %q is not linked to task %q", jobID, taskID)
		}
		t.acceptFacts(at, e.now())
		t.Wake.SetupKey, t.Wake.Schedule = "", ""
		if t.FaultKey == faultSetup && t.Open() && t.PendingClose == "" {
			t.clearFault()
		}
		return true, nil
	})
}

// Closed records double as a cleanup queue. Before link, only an exact
// setup marker can identify the paused job. Afterwards use the owned ID.
type Removal struct {
	TaskID      string `json:"task_id"`
	JobID       string `json:"job_id"`
	PauseReason string `json:"pause_reason"`
}

func (t *Task) removal() *Removal {
	w := &t.Wake
	if t.Open() || w.Kind != WakeJob || w.JobRemoved {
		return nil
	}
	if w.JobOwned && w.JobID != "" {
		return &Removal{TaskID: t.ID, JobID: w.JobID}
	}
	if w.SetupKey != "" && w.JobID == "" {
		return &Removal{TaskID: t.ID, PauseReason: "Awaiting task link: " + w.SetupKey}
	}
	return nil
}

// removals returns the cron jobs that closed tasks leave behind and that no
// open task links: all of them, or only those the given task linked as well.
func (s *Store) removals(taskID string) (pending []Removal) {
	linked := map[string]bool{}
	for i := range s.Tasks {
		if t := &s.Tasks[i]; t.Open() && t.Wake.JobID != "" {
			linked[t.Wake.JobID] = true
		}
	}
	task := s.FindByID(taskID)
	for i := range s.Tasks {
		item := s.Tasks[i].removal()
		if item == nil || linked[item.JobID] {
			continue
		}
		if taskID == "" || item.TaskID == taskID || (task != nil && item.JobID != "" && item.JobID == task.Wake.JobID) {
			pending = append(pending, *item)
		}
	}
	return pending
}

// deliveryTask is the open task whose thread gets what a job made here
// delivers: the task it was made for or, once that closes, the first other one
// that links it. It is nil for a job the user made.
func (s *Store) deliveryTask(jobID string) *Task {
	made := false
	var other *Task
	for i := range s.Tasks {
		t := &s.Tasks[i]
		if jobID == "" || t.Wake.JobID != jobID {
			continue
		}
		made = made || t.Wake.JobOwned
		if !t.Open() || t.PendingClose != "" {
			continue
		}
		if t.Wake.JobOwned {
			return t
		}
		if other == nil && displayComplete(t) {
			other = t
		}
	}
	if !made {
		return nil
	}
	return other
}

// jobTarget moves the task's cron job from one place to the task's thread.
func (e *Env) jobTarget(t *Task, from string) *JobTarget {
	return &JobTarget{JobID: t.Wake.JobID, Previous: from, Delivery: t.address(), URL: ThreadURL(e.GuildID, t.ThreadID)}
}

// address is the task's thread as cron names a place to deliver to.
func (t *Task) address() string { return "discord:" + t.ChannelID + ":" + t.ThreadID }

func Removals(e *Env, taskID string) (pending []Removal, err error) {
	err = WithStore(e.Home, func(s *Store) (bool, error) {
		pending = s.removals(taskID)
		return false, nil
	})
	return pending, err
}

func Removed(e *Env, item Removal) error {
	return WithStore(e.Home, func(s *Store) (bool, error) {
		t := s.FindByID(item.TaskID)
		if t == nil {
			return false, errf("no task %q", item.TaskID)
		}
		pending := t.removal()
		if pending == nil || *pending != item {
			return false, errf("watcher cleanup changed for %q", item.TaskID)
		}
		t.Wake.JobRemoved = true
		t.Wake.SetupKey, t.Wake.Prompt, t.Wake.Schedule, t.Wake.PromptKeys = "", "", "", nil
		return true, nil
	})
}
