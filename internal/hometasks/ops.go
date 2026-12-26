package hometasks

import (
	"strings"
	"time"
)

// ChannelMeta records how the tasks channel was actually provisioned: its
// real kind (forum, or text when Discord refused a forum) and, for forums,
// the tag name→id map used to show state.
type ChannelMeta struct {
	ID   string            `json:"id"`
	Kind int               `json:"kind"`
	Tags map[string]string `json:"tags,omitempty"`
}

// Env carries everything an op needs that the Python bridge gathers per
// profile home. Token travels inside the stdio request — never argv.
type Env struct {
	Home    string
	Token   string
	APIBase string
	GuildID string
	OwnerID string
	Channel ChannelMeta
	Origin  *Origin // the conversation that creates a task, if any
	Profile string  // the profile that creates a task, also without a conversation
	Now     time.Time

	client *Client
}

// These bound the time a tick may spend on Discord, so a few hanging threads
// cannot hold up everyone else. The bridge kills a call after 120 s; a tick
// must end well before that to report its results. One task's share covers
// two requests that hang, so a broken lookup cannot hold back its reminder.
const (
	taskLimit = 20 * time.Second
	tickLimit = 80 * time.Second
)

func (e *Env) discord() *Client {
	if e.client == nil {
		e.client = NewClient(e.Token, e.APIBase)
	}
	return e.client
}

func (e *Env) now() time.Time {
	if e.Now.IsZero() {
		return time.Now().UTC()
	}
	return e.Now
}

// CreateResult is what the tool hands back to the model.
type CreateResult struct {
	Task      Task   `json:"task"`
	ThreadURL string `json:"thread_url"`
}

// CloseResult covers finish and drop.
type CloseResult struct {
	Task        Task       `json:"task"`
	ThreadURL   string     `json:"thread_url"`
	RemoveJobID string     `json:"remove_job_id,omitempty"` // set only for feature-created jobs
	Retarget    *JobTarget `json:"retarget,omitempty"`      // set when that job lives on for another task
	AlreadyDone bool       `json:"already_done,omitempty"`
}

// TickResult summarises one check pass for the bridge to log.
type TickResult struct {
	Actions  []string    `json:"actions"`
	Errors   []string    `json:"errors,omitempty"`
	Retarget []JobTarget `json:"retarget,omitempty"`
}

// JobTarget moves the deliveries of a cron job this feature made, never those
// of a job the user made.
type JobTarget struct {
	JobID    string `json:"job_id"`
	Previous string `json:"previous"`
	Delivery string `json:"delivery"`
	URL      string `json:"url"`
}

// validateEnv refuses ops against an unprovisioned or unconfigured home.
func validateEnv(e *Env) error {
	if e.Home == "" {
		return errf("no home given")
	}
	if e.Channel.ID == "" {
		return errf("no tasks channel recorded; run /sethomeserver first")
	}
	if e.Token == "" {
		return errf("no Discord bot token available")
	}
	return nil
}

func (in CreateInput) task() Task {
	return Task{
		ID: in.ID, Title: in.Title, Type: in.Type, What: in.What, HearBack: in.HearBack,
		StopCondition: in.StopCondition, SourceLink: in.SourceLink, Progress: oneLine(in.Progress),
		Wake: in.Wake, OwnerID: in.OwnerID,
	}
}

// Create validates, persists (state "creating"), then builds the Discord
// display. Tick resumes from the durable record and checks for orphans.
func Create(e *Env, in CreateInput) (*CreateResult, error) {
	if err := validateEnv(e); err != nil {
		return nil, err
	}
	if err := ValidateCreate(in); err != nil {
		return nil, err
	}
	now := e.now().UTC().Format(time.RFC3339)
	if in.OwnerID == "" {
		in.OwnerID = e.OwnerID
	}
	task := in.task()
	task.State, task.ChannelID, task.ChannelKind = StateCreating, e.Channel.ID, e.Channel.Kind
	task.NoOrphan, task.CreatedAt, task.UpdatedAt = true, now, now
	task.Late = task.pastFinish(e.now())
	if task.ID == "" {
		task.ID = NextID()
	}
	if task.Wake.Kind == WakeJob && task.Wake.Prompt != "" && task.Wake.Schedule != "" {
		task.Wake.SetupKey = NextID()
	}
	err := WithStore(e.Home, func(s *Store) (bool, error) {
		if s.FindByID(task.ID) != nil {
			return false, errf("task id %q already exists", task.ID)
		}
		s.Tasks = append(s.Tasks, task)
		s.keepOrigin(task.ID, e.Profile, e.Origin)
		return true, nil
	})
	if err != nil {
		return nil, err
	}
	if err := ensureDisplay(e, task.ID, "create"); err != nil {
		return &CreateResult{Task: task}, err
	}
	var final Task
	if err := WithStore(e.Home, func(s *Store) (bool, error) {
		t := s.FindByID(task.ID)
		if t == nil {
			return false, errf("task %q vanished mid-create", task.ID)
		}
		if t.State == StateCreating {
			t.State = StateOpen
			t.syncOpenState()
		}
		t.UpdatedAt = now
		final = *t
		return true, nil
	}); err != nil {
		return &CreateResult{Task: task}, err
	}
	return &CreateResult{Task: final, ThreadURL: ThreadURL(e.GuildID, final.ThreadID)}, nil
}

// LinkJob records the cron job created for a WakeJob task after the thread
// exists (the job's delivery targets the thread). Python owns cron writes.
func LinkJob(e *Env, taskID, jobID string) (*Task, error) {
	var out Task
	err := WithStore(e.Home, func(s *Store) (bool, error) {
		t := s.FindByID(taskID)
		if t == nil {
			return false, errf("no task %q", taskID)
		}
		if t.Wake.Kind != WakeJob {
			return false, errf("task %q does not take a new-job wake", taskID)
		}
		if !t.Open() || t.PendingClose != "" || !displayComplete(t) || jobID == "" || (t.Wake.JobID != "" && t.Wake.JobID != jobID) {
			return false, errf("task %q cannot accept watcher %q", taskID, jobID)
		}
		t.Wake.JobID = jobID
		t.Wake.JobOwned = true
		t.UpdatedAt = e.now().UTC().Format(time.RFC3339)
		out = *t
		return true, nil
	})
	return &out, err
}

// List returns tasks, open-only unless includeClosed.
func List(e *Env, includeClosed bool) ([]Task, error) {
	out := []Task{} // an empty list, never null
	err := WithStore(e.Home, func(s *Store) (bool, error) {
		for _, t := range s.SortedTasks() {
			if includeClosed || t.Open() {
				out = append(out, t)
			}
		}
		return false, nil
	})
	if err != nil {
		return nil, err
	}
	return out, nil
}

// UpdateInput carries optional field edits; nil means unchanged.
type UpdateInput struct {
	Title              *string `json:"title,omitempty"`
	What               *string `json:"what,omitempty"`
	HearBack           *string `json:"hear_back,omitempty"`
	StopCondition      *string `json:"stop_condition,omitempty"`
	SourceLink         *string `json:"source_link,omitempty"`
	DueAt              *string `json:"due_at,omitempty"`
	RepeatEverySeconds *int64  `json:"repeat_every_seconds,omitempty"`
	CheckBy            *string `json:"check_by,omitempty"`
	Progress           *string `json:"progress,omitempty"`
	NeedsYou           *string `json:"needs_you,omitempty"`
	NeedsYouLink       *string `json:"needs_you_link,omitempty"`
	NeedsYouReply      *string `json:"needs_you_reply,omitempty"`
}

// edit applies the changes to a task's text. Only its source link may be
// cleared; the rest is required.
func (t *Task) edit(upd UpdateInput) error {
	for _, field := range []struct {
		name        string
		value, into *string
	}{
		{"title", upd.Title, &t.Title},
		{"what", upd.What, &t.What},
		{"hear_back", upd.HearBack, &t.HearBack},
		{"stop_condition", upd.StopCondition, &t.StopCondition},
		{"source_link", upd.SourceLink, &t.SourceLink},
	} {
		if field.value == nil {
			continue
		}
		text := strings.TrimSpace(*field.value)
		if text == "" && field.name != "source_link" {
			return errf("updates: %s is blank", field.name)
		}
		*field.into = text
	}
	return nil
}

// Update edits a task's record and refreshes the thread's state display. The
// thread is renamed only when the title itself changed — Discord strictly
// rate-limits renames, so state changes ride tags/starter edits instead. An
// error that comes with a task is only about pinging its saved question,
// which the next check retries.
func Update(e *Env, ref string, upd UpdateInput) (*Task, error) {
	if err := validateEnv(e); err != nil {
		return nil, err
	}
	var after Task
	err := WithStore(e.Home, func(s *Store) (bool, error) {
		t := s.ResolveTask(ref)
		if t == nil {
			return false, errf("no task with id or thread %q", ref)
		}
		if !t.Open() {
			return false, errf("task %q is closed (%s); create a new one", t.ID, t.State)
		}
		if t.PendingClose != "" {
			return false, errTaskBusy
		}
		if t.OwnerID == "" {
			t.OwnerID = e.OwnerID
		}
		if err := t.edit(upd); err != nil {
			return false, err
		}
		// Before due_at: a new due time starts the schedule afresh.
		if upd.RepeatEverySeconds != nil {
			if t.Wake.Kind != WakeDue {
				return false, errf("repeat_every_seconds requires a due wake, not %s", t.Wake.Kind)
			}
			if err := checkRepeat(*upd.RepeatEverySeconds); err != nil {
				return false, errf("updates: repeat_every_seconds: %v", err)
			}
			t.setRepeat(*upd.RepeatEverySeconds, e.now())
		}
		if upd.DueAt != nil {
			if t.Wake.Kind != WakeDue {
				return false, errf("due_at requires a due wake, not %s", t.Wake.Kind)
			}
			parsed, perr := ParseDueTime(*upd.DueAt, e.now())
			if perr != nil {
				return false, errf("updates: due_at: %v", perr)
			}
			if movedTime(t.Wake.DueAt, parsed) {
				t.Wake.DueAt = parsed.UTC().Format(time.RFC3339Nano)
				t.WakeSequence++
				t.LastPostedFor, t.OwedSlot = "", ""
			}
		}
		if upd.CheckBy != nil {
			if t.Wake.Kind != WakeCheckBy {
				return false, errf("check_by requires a check_by wake, not %s", t.Wake.Kind)
			}
			parsed, perr := ParseDueTime(*upd.CheckBy, e.now())
			if perr != nil {
				return false, errf("updates: check_by: %v", perr)
			}
			if movedTime(t.Wake.CheckBy, parsed) {
				t.ReleaseClaim(t.wakeClaim("checkby"))
				t.Wake.CheckBy = parsed.UTC().Format(time.RFC3339Nano)
				t.WakeSequence++
				t.CheckByPinged = false
				t.syncOpenState()
			}
		}
		if err := t.reportWork(upd, e.now()); err != nil {
			return false, err
		}
		if err := t.setRequest(upd); err != nil {
			return false, err
		}
		t.UpdatedAt = e.now().UTC().Format(time.RFC3339)
		after = *t
		return true, nil
	})
	if err != nil {
		return nil, err
	}
	// The store is the truth, so a Discord hiccup must not fail the edit.
	// Whatever is not shown yet stays owed and the tick retries it.
	_ = e.syncDisplay(after.ID)
	if upd.NeedsYou != nil && after.needPending() {
		err = e.deliverNeed(&after)
	}
	return &after, err
}

// Finish posts the result with an owner ping, closes the thread, and reports
// the owned job (if any) for the Python side to remove. Idempotent: a
// second finish on a closed task returns AlreadyDone without re-posting.
func Finish(e *Env, ref, result string) (*CloseResult, error) {
	return closeTask(e, ref, result, StateDone)
}

// Drop closes without a result ping.
func Drop(e *Env, ref, reason string) (*CloseResult, error) {
	return closeTask(e, ref, reason, StateDropped)
}

var (
	errTaskBusy  = errf("task has an action in progress; retry shortly") // nothing was saved
	errCloseBusy = errf("another action on the task is in progress")
)

// closeTask saves the outcome before it delivers it. An error that comes with
// a result is only about the delivery, which the next check completes.
func closeTask(e *Env, ref, text string, state string) (*CloseResult, error) {
	if err := validateEnv(e); err != nil {
		return nil, err
	}
	if state == StateDone && text == "" {
		return nil, errf("finish needs a result to post")
	}
	const claimKey = "close"
	// Phase 1: resolve + claim under the store lock.
	var task Task
	var closed *CloseResult
	saved := false
	err := WithStore(e.Home, func(s *Store) (bool, error) {
		t := s.ResolveTask(ref)
		if t == nil {
			return false, errf("no task with id or thread %q", ref)
		}
		if !t.Open() {
			closed = e.closeResult(s, t, true)
			return false, nil
		}
		if t.OwnerID == "" {
			t.OwnerID = e.OwnerID
		}
		if t.PendingClose != "" && (t.PendingClose != state || t.CloseReason != text) {
			return false, errf("task %q already has a pending %s outcome", t.ID, t.PendingClose)
		}
		saved = t.PendingClose != ""
		task = *t
		for key := range t.Claims {
			if key == displayClaim || !t.ClaimHeld(key, e.now()) {
				continue
			}
			if saved {
				return false, errCloseBusy
			}
			return false, errTaskBusy
		}
		t.PendingClose, t.CloseReason = state, text
		t.AcquireClaim(claimKey, e.now())
		task = *t
		return true, nil
	})
	if err != nil {
		if saved {
			return e.closeLater(task, err)
		}
		return nil, err
	}
	if closed != nil {
		return closed, nil
	}
	if err := e.deliverClose(&task); err != nil {
		e.releaseClaim(task.ID, claimKey)
		return e.closeLater(task, err)
	}
	// Phase 3: finalize.
	err = WithStore(e.Home, func(s *Store) (bool, error) {
		t := s.FindByID(task.ID)
		if t == nil || !t.Open() || t.PendingClose != state || t.ThreadID != task.ThreadID {
			return false, errf("task %q changed mid-close", task.ID)
		}
		now := e.now().UTC().Format(time.RFC3339)
		t.State = state
		t.ClosedAt = now
		t.UpdatedAt = now
		t.PendingClose, t.CloseTries = "", 0
		if state == StateDone {
			t.Result = text
		}
		t.ReleaseClaim(claimKey)
		closed = e.closeResult(s, t, false)
		return true, nil
	})
	if err != nil {
		e.releaseClaim(task.ID, claimKey)
		return e.closeLater(task, err)
	}
	return closed, nil
}

// closeLater answers for a saved outcome that err kept from completing here.
// Another process may have completed it meanwhile.
func (e *Env) closeLater(task Task, err error) (*CloseResult, error) {
	result := e.closeResult(&Store{}, &task, false)
	_ = WithStore(e.Home, func(s *Store) (bool, error) {
		if t := s.FindByID(task.ID); t != nil && !t.Open() {
			result, err = e.closeResult(s, t, true), nil
		}
		return false, nil
	})
	return result, err
}

func (e *Env) closeResult(s *Store, t *Task, already bool) *CloseResult {
	result := &CloseResult{Task: *t, ThreadURL: ThreadURL(e.GuildID, t.ThreadID), AlreadyDone: already}
	for _, item := range s.removals(t.ID) {
		result.RemoveJobID = item.JobID
	}
	// A delivery before the next check would reopen the closed thread.
	if to := s.deliveryTask(t.Wake.JobID); to != nil && !to.Wake.JobOwned {
		result.Retarget = e.jobTarget(to, t.address())
	}
	return result
}

// A thread POST may have landed before we could save its ID. Never
// create a replacement during drop or use a title as proof of ownership.
func (e *Env) findDisplay(t *Task) (string, string, error) {
	client := e.discord()
	if t.ChannelKind == ChannelKindForum {
		if t.NoOrphan {
			return "", "", nil
		}
		var others []string
		if err := WithStore(e.Home, func(s *Store) (bool, error) {
			for i := range s.Tasks {
				if other := &s.Tasks[i]; other.ID != t.ID && other.ThreadID != "" {
					others = append(others, other.ThreadID)
				}
			}
			return false, nil
		}); err != nil {
			return "", "", err
		}
		id, first, err := client.FindActiveThread(e.GuildID, t.ChannelID, "", t.ID, others...)
		if id != "" {
			return id, first, nil
		}
		// It cannot have been archived before the task existed, by either clock.
		created, _ := ParseTime(t.CreatedAt)
		archived, first, archivedErr := client.FindArchivedThread(t.ChannelID, t.ID, created.Add(-clockStep), others...)
		if archived == "" && err != nil {
			return "", "", err
		}
		return archived, first, archivedErr
	}
	if t.StarterMessageID == "" {
		return "", "", nil // persisted before attempting a text thread
	}
	msg, err := client.GetMessage(t.ChannelID, t.StarterMessageID)
	if err != nil || msg.Thread == nil {
		return "", "", err
	}
	return msg.Thread.ID, "", nil
}

// A vanished display suffices for a quiet drop, never for a result.
func (e *Env) deliverClose(t *Task) error {
	finish := t.PendingClose == StateDone
	if finish && t.OwnerID == "" {
		return errOwnerPending
	}
	if !finish && t.ThreadID == "" {
		id, first, err := e.findDisplay(t)
		if IsNotFound(err) {
			return nil
		}
		if err != nil || id == "" {
			return err
		}
		// Saved first: if this stops halfway, the next check goes on with it.
		if err := WithStore(e.Home, func(s *Store) (bool, error) {
			live := s.FindByID(t.ID)
			if live == nil || live.PendingClose != StateDropped || live.ThreadID != "" {
				return false, errCloseBusy
			}
			live.ThreadID, live.FirstMessageID = id, first
			*t = *live
			return true, nil
		}); err != nil {
			return err
		}
	}
	if t.ThreadID != "" && (!finish || displayComplete(t)) {
		err := e.postAndArchive(t)
		if !IsNotFound(err) {
			return err
		}
	}
	if !finish {
		return nil
	}
	if _, err := e.discord().GetChannel(e.Channel.ID); err != nil {
		return err
	}
	if err := WithStore(e.Home, func(s *Store) (bool, error) {
		live := s.FindByID(t.ID)
		if live == nil || live.PendingClose != StateDone || live.ThreadID != t.ThreadID {
			return false, errCloseBusy
		}
		if _, ok := live.AcquireClaim("create", e.now()); !ok {
			return false, errDisplayBusy
		}
		if displayComplete(live) || live.ChannelID != e.Channel.ID {
			live.resetDisplay(e.Channel)
		}
		return true, nil
	}); err != nil {
		return err
	}
	if err := ensureDisplay(e, t.ID, "create", true); err != nil {
		return err
	}
	if err := WithStore(e.Home, func(s *Store) (bool, error) {
		live := s.FindByID(t.ID)
		if live == nil || !displayComplete(live) || live.PendingClose != StateDone {
			return false, errCloseBusy
		}
		*t = *live
		return false, nil
	}); err != nil {
		return err
	}
	return e.postAndArchive(t)
}

func (e *Env) postAndArchive(t *Task) error {
	client := e.discord()
	nonce := ActionNonce(t.ID, "close:"+t.PendingClose)
	_, found, err := client.MessageWithNonce(t.ThreadID, nonce)
	if err != nil {
		return err
	}
	if !found {
		body, notify := DropMessage(t), []string(nil)
		if t.PendingClose == StateDone {
			body, notify = FinishMessage(t, t.CloseReason), []string{t.OwnerID}
		}
		if _, err := client.PostMessage(t.ThreadID, body, nonce, notify...); err != nil {
			return err
		}
	}
	// Posting reopens an archived thread; finding an earlier post does not.
	if err := e.showOutcome(t, found); err != nil {
		return err
	}
	return client.ArchiveThread(t.ThreadID, true)
}
