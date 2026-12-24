package hometasks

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
				Prompt: JobPrompt(t, ThreadURL(e.GuildID, t.ThreadID), w.Prompt), Schedule: w.Schedule,
				Delivery: "discord:" + t.ChannelID + ":" + t.ThreadID,
			})
		}
		return false, nil
	})
	return work, err
}

func Activated(e *Env, taskID, jobID string) error {
	return WithStore(e.Home, func(s *Store) (bool, error) {
		t := s.FindByID(taskID)
		if t == nil || t.Wake.Kind != WakeJob || !t.Wake.JobOwned || t.Wake.JobID != jobID {
			return false, errf("watcher %q is not linked to task %q", jobID, taskID)
		}
		t.Wake.SetupKey, t.Wake.Prompt, t.Wake.Schedule = "", "", ""
		return true, nil
	})
}
