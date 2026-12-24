package hometasks

import "errors"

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

func Watchers(e *Env, taskID string) ([]WatcherWork, error) {
	var work []WatcherWork
	err := WithStore(e.Home, func(s *Store) (bool, error) {
		for i := range s.Tasks {
			t := &s.Tasks[i]
			if taskID != "" && t.ID != taskID {
				continue
			}
			w := &t.Wake
			if w.Kind != WakeJob || w.SetupKey == "" || !t.Open() || t.PendingClose != "" || !displayComplete(t) || t.State == StateCreating {
				continue
			}
			work = append(work, WatcherWork{
				TaskID: t.ID, JobID: w.JobID, PauseReason: "Awaiting task link: " + w.SetupKey,
				Prompt: t.jobPrompt(e.GuildID), Schedule: w.Schedule,
				Delivery: "discord:" + t.ChannelID + ":" + t.ThreadID,
			})
		}
		return false, nil
	})
	return work, err
}

const faultSetup = "job_setup"

// Setup can finish in another process before a queued error is reported.
func WatcherError(e *Env, taskID, reason string) error {
	t := e.reloadTask(taskID)
	if t == nil || t.Wake.SetupKey == "" {
		return nil
	}
	err := e.observeFault(t, faultSetup, "watcher setup failed: "+reason, JobFacts{}, &TickResult{})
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
		t.Wake.SetupKey, t.Wake.Prompt, t.Wake.Schedule = "", "", ""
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

func Removals(e *Env, taskID string) ([]Removal, error) {
	var pending []Removal
	err := WithStore(e.Home, func(s *Store) (bool, error) {
		for i := range s.Tasks {
			t := &s.Tasks[i]
			if taskID != "" && taskID != t.ID {
				continue
			}
			if item := t.removal(); item != nil {
				pending = append(pending, *item)
			}
		}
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
		t.Wake.SetupKey, t.Wake.Prompt, t.Wake.Schedule = "", "", ""
		return true, nil
	})
}
