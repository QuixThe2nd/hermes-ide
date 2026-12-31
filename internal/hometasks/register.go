package hometasks

// NewThread is a thread the agent may not answer in yet. The gateway has to
// listen there without a mention, and the thread's session has to open with
// the task. Python owns both stores.
type NewThread struct {
	TaskID      string `json:"task_id"`
	ThreadID    string `json:"thread_id"`
	ThreadName  string `json:"thread_name"`
	OpeningText string `json:"opening_text"`
	Marker      string `json:"marker"` // in every opening for this task, whatever was edited since
}

// Unregistered lists what is owed: every finished thread that Registered has
// not confirmed. New threads, replacements and records from before
// registrations were kept all look the same here, so a crash at any point
// only leaves the thread on this list. Closed tasks count, because a reply
// reopens an archived thread.
func Unregistered(e *Env) ([]NewThread, error) {
	owed := []NewThread{}
	err := WithStore(e.Home, func(s *Store) (bool, error) {
		for _, t := range s.SortedTasks() {
			if t.State == StateCreating || !displayComplete(&t) || t.RegisteredThread == t.ThreadID {
				continue
			}
			owed = append(owed, NewThread{
				TaskID: t.ID, ThreadID: t.ThreadID, ThreadName: ThreadName(&t),
				OpeningText: opening(&t, recordTime), Marker: TaskIDMarker(t.ID),
			})
		}
		return false, nil
	})
	return owed, err
}

// Registered confirms one thread. A thread replaced in the meantime confirms
// nothing, so its replacement stays owed.
func Registered(e *Env, taskID, threadID string) error {
	return WithStore(e.Home, func(s *Store) (bool, error) {
		t := s.FindByID(taskID)
		if t == nil {
			return false, errf("no task %q", taskID)
		}
		if threadID == "" || t.ThreadID != threadID || t.RegisteredThread == threadID {
			return false, nil
		}
		t.RegisteredThread = threadID
		return true, nil
	})
}
