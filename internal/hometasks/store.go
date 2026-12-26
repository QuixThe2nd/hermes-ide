package hometasks

import (
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"time"
)

// Store is the durable task set for one profile home. The JSON file is the
// source of truth; Discord only displays it.
type Store struct {
	Version int    `json:"version"`
	Tasks   []Task `json:"tasks"`
	// Origins are the conversations and profiles that created tasks, by task ID.
	// They are kept apart because whole tasks are handed to the model. Older
	// builds drop them, and any profile then finds the task.
	Origins map[string]Origin `json:"origins,omitempty"`
	// NextTask is where the next tick starts, saved when one ran out of time.
	NextTask string `json:"next_task,omitempty"`
	// Redacted is missing from files that an older build wrote. It kept error
	// text as the cron store had it, credentials included.
	Redacted bool `json:"redacted"`
}

// Task is one tracked task. See spec.go for the state/wake vocabularies.
type Task struct {
	ID            string `json:"id"`
	Title         string `json:"title"`
	Type          string `json:"type"`
	What          string `json:"what"`
	HearBack      string `json:"hear_back"`
	StopCondition string `json:"stop_condition"`
	SourceLink    string `json:"source_link,omitempty"`
	State         string `json:"state"`
	Wake          Wake   `json:"wake"`

	// Discord display-side identifiers. ChannelKind records the ACTUAL
	// provisioned kind (forum or fallback text).
	ChannelID        string `json:"channel_id"`
	ChannelKind      int    `json:"channel_kind"`
	ThreadID         string `json:"thread_id,omitempty"`
	RegisteredThread string `json:"registered_thread,omitempty"`  // the thread the agent is known to answer in
	DisplayKey       string `json:"display_key,omitempty"`        // nonce generation for resumable repairs
	StarterMessageID string `json:"starter_message_id,omitempty"` // text mode
	FirstMessageID   string `json:"first_message_id,omitempty"`
	OwnerID          string `json:"owner_id,omitempty"`
	// NoOrphan is set while every thread creation is accounted for. Without it
	// (an answer was lost, or an older record) a thread may exist unrecorded.
	NoOrphan bool `json:"no_orphan,omitempty"`
	// Shown is what Discord last confirmed, by display part. Anything that
	// differs from the record is still owed. A part that is not listed is
	// unknown: its edit is unconfirmed, or the record is older.
	Shown map[string]string `json:"shown,omitempty"`

	// Reminder bookkeeping. LastPostedFor is the due instance (RFC3339) that
	// is covered, with all before it — the exactly-once watermark. OwedSlot is
	// an uncovered one from before the repeat interval changed. ReminderAnswered
	// is set once the owner has answered the last one posted.
	LastPostedFor    string `json:"last_posted_for,omitempty"`
	OwedSlot         string `json:"owed_slot,omitempty"`
	ReminderAnswered bool   `json:"reminder_answered,omitempty"`
	WakeSequence     uint64 `json:"wake_sequence,omitempty"` // incremented on real deadline moves, not retries

	// Claims serialises in-flight Discord actions across processes; a fresh
	// claim means another process owns the action right now.
	Claims map[string]Claim `json:"claims,omitempty"`

	// FaultSequence identifies the incident, not each cause. FaultSince is
	// when it began. FaultKey and FaultCause are what the task shows now.
	// Faults holds every cause seen in the incident; a false entry records an
	// attempted delivery even if Discord never returns a reply. FaultCauses
	// has the text of those that still have to be put right; older builds drop it.
	FaultKey      string            `json:"fault_key,omitempty"`
	FaultCause    string            `json:"fault_cause,omitempty"`
	FaultPinged   bool              `json:"fault_pinged,omitempty"`
	FaultSequence uint64            `json:"fault_sequence,omitempty"`
	FaultSince    string            `json:"fault_since,omitempty"`
	Faults        map[string]bool   `json:"faults,omitempty"`
	FaultCauses   map[string]string `json:"fault_causes,omitempty"`
	CheckByPinged bool              `json:"check_by_pinged,omitempty"`

	// Working tasks only. Late is saved, not derived from the clock, so that
	// what was drawn can be compared with it. ReportedAt is the last update.
	// StallOver says that one came after the ping in CheckByPinged.
	Progress   string `json:"progress,omitempty"`
	Late       bool   `json:"late,omitempty"`
	ReportedAt string `json:"reported_at,omitempty"`
	StallOver  bool   `json:"stall_over,omitempty"`

	// JobCheckedAt is when the last facts used for this task were read.
	JobCheckedAt string `json:"job_checked_at,omitempty"`
	// LateChecks counts the checks that found the job late with no sign of the
	// scheduler since. Unlike a time it leaves out how long the gateway was
	// down, yet it survives restarts.
	LateChecks int `json:"late_checks,omitempty"`

	// An unanswered agent request is independent of job health and wakes. Its
	// link and reply are optional and go with it.
	NeedsYou      string `json:"needs_you,omitempty"`
	NeedsYouLink  string `json:"needs_you_link,omitempty"`
	NeedsYouReply string `json:"needs_you_reply,omitempty"`
	NeedPinged    bool   `json:"need_pinged,omitempty"`
	NeedSequence  uint64 `json:"need_sequence,omitempty"`

	CreatedAt    string `json:"created_at"`
	UpdatedAt    string `json:"updated_at"`
	ClosedAt     string `json:"closed_at,omitempty"`
	PendingClose string `json:"pending_close,omitempty"` // reserves CloseReason until delivered and archived
	CloseTries   int    `json:"close_tries,omitempty"`   // failed attempts to show the outcome
	CloseReason  string `json:"close_reason,omitempty"`
	Result       string `json:"result,omitempty"`
}

// Claim is a durable cross-process lock on one Discord action. Nonce is
// deterministic per (task, claim key) so a crash between send and save
// retries with the SAME nonce and Discord dedupes (enforce_nonce).
type Claim struct {
	Nonce string `json:"nonce"`
	At    string `json:"at"` // RFC3339 acquisition time
}

// Open reports whether the task is still live (anything not closed).
func (t *Task) Open() bool {
	return t.State != StateDone && t.State != StateDropped
}

// CorruptError reports an unreadable store. The file is preserved in place;
// callers must surface it, never overwrite it.
type CorruptError struct {
	Path string
	Err  error
}

func (e *CorruptError) Error() string {
	return fmt.Sprintf("hometasks: task store %s is corrupt (%v); preserved in place, fix or remove it by hand", e.Path, e.Err)
}

// StorePath locates one home's task store.
func StorePath(home string) string {
	return filepath.Join(home, "home_server", "tasks.json")
}

func lockPath(home string) string {
	return filepath.Join(home, "home_server", ".tasks.json.lock")
}

// createFailed is how the bridge starts the reason of a drop that undoes a
// create whose cron job was refused.
const createFailed = "cron job creation failed"

// LoadStore reads the store; a missing file is an empty store, a malformed
// one is a CorruptError.
func LoadStore(home string) (*Store, error) {
	path := StorePath(home)
	raw, err := os.ReadFile(path)
	if errors.Is(err, os.ErrNotExist) {
		return &Store{Version: 1, Redacted: true}, nil
	}
	if err != nil {
		return nil, errf("reading task store: %v", err)
	}
	var store Store
	if err := json.Unmarshal(raw, &store); err != nil {
		return nil, &CorruptError{Path: path, Err: err}
	}
	if store.Version != 1 || store.Tasks == nil {
		return nil, &CorruptError{Path: path, Err: errors.New("expected version 1 and a tasks array")}
	}
	seen := make(map[string]bool, len(store.Tasks))
	for i := range store.Tasks {
		id := store.Tasks[i].ID
		if id == "" || seen[id] {
			return nil, &CorruptError{Path: path, Err: fmt.Errorf("missing or duplicate task id at index %d", i)}
		}
		seen[id] = true
	}
	if !store.Redacted {
		store.dropRawErrors()
	}
	return &store, nil
}

// dropRawErrors keeps the fixed wording before the colon and drops the error
// quoted after it. The next check of the job supplies a redacted one.
func (s *Store) dropRawErrors() {
	for i := range s.Tasks {
		t := &s.Tasks[i]
		t.FaultCause, _, _ = strings.Cut(t.FaultCause, ": ")
		t.FaultCauses = nil
		if strings.HasPrefix(t.CloseReason, createFailed+": ") {
			t.CloseReason = createFailed
		}
	}
}

// SaveStore writes the store atomically (temp file + rename) with 0600
// permissions.
func SaveStore(home string, store *Store) error {
	path := StorePath(home)
	if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
		return errf("creating task store dir: %v", err)
	}
	store.Redacted = true
	if store.Tasks == nil {
		store.Tasks = []Task{}
	}
	raw, err := json.MarshalIndent(store, "", "  ")
	if err != nil {
		return errf("encoding task store: %v", err)
	}
	tmp := path + ".tmp"
	if err := os.WriteFile(tmp, append(raw, '\n'), 0o600); err != nil {
		return errf("writing task store: %v", err)
	}
	if err := os.Rename(tmp, path); err != nil {
		return errf("committing task store: %v", err)
	}
	return nil
}

// WithStore runs fn under the store's cross-process lock. fn receives the
// loaded store and returns whether it changed anything; the store is saved
// only when it did, or when loading it dropped an older build's raw errors.
func WithStore(home string, fn func(*Store) (changed bool, err error)) error {
	unlock, err := lockStore(home)
	if err != nil {
		return err
	}
	defer unlock()
	store, err := LoadStore(home)
	if err != nil {
		return err
	}
	changed, err := fn(store)
	if err != nil {
		return err
	}
	if !changed && store.Redacted {
		return nil
	}
	return SaveStore(home, store)
}

// FindByID returns the task with the given id, or nil.
func (s *Store) FindByID(id string) *Task {
	for i := range s.Tasks {
		if s.Tasks[i].ID == id {
			return &s.Tasks[i]
		}
	}
	return nil
}

// FindByThread returns the task owning the given Discord thread id, or nil.
// The conversation may only know the thread that was replaced last.
func (s *Store) FindByThread(threadID string) *Task {
	for i := range s.Tasks {
		if t := &s.Tasks[i]; threadID != "" && (t.ThreadID == threadID || t.DisplayKey == repairOf(threadID)) {
			return t
		}
	}
	return nil
}

// ResolveTask accepts a task ID or a thread ID (the tool contract lets the
// model pass either).
func (s *Store) ResolveTask(ref string) *Task {
	if ref == "" {
		return nil
	}
	if t := s.FindByID(ref); t != nil {
		return t
	}
	return s.FindByThread(ref)
}

// OpenTasks returns open tasks in stable (creation) order.
func (s *Store) OpenTasks() []*Task {
	var out []*Task
	for i := range s.Tasks {
		if s.Tasks[i].Open() {
			out = append(out, &s.Tasks[i])
		}
	}
	return out
}

// SortedTasks returns all tasks sorted by creation time then id.
func (s *Store) SortedTasks() []Task {
	out := make([]Task, len(s.Tasks))
	copy(out, s.Tasks)
	sort.SliceStable(out, func(i, j int) bool {
		if out[i].CreatedAt != out[j].CreatedAt {
			return out[i].CreatedAt < out[j].CreatedAt
		}
		return out[i].ID < out[j].ID
	})
	return out
}

// claimKey separators: claim keys embed the task id and an action instance
// (e.g. "reminder:2026-12-24T09:00:00Z"), never user text.
func claimKey(parts ...string) string {
	key := ""
	for i, p := range parts {
		if i > 0 {
			key += ":"
		}
		key += p
	}
	return key
}

// AcquireClaim marks the action owned by this process. It reports false when
// another process holds a fresh claim; a stale claim (older than the TTL,
// i.e. its owner crashed) is retaken with the SAME nonce so the retried
// Discord send dedupes server-side. The nonce is deterministic per (task,
// claim key) so crash-retry and cross-process retry converge on one nonce.
func (t *Task) AcquireClaim(key string, now time.Time) (nonce string, ok bool) {
	if t.Claims == nil {
		t.Claims = map[string]Claim{}
	}
	nonce = ActionNonce(t.ID, key)
	if existing, held := t.Claims[key]; held {
		at, err := ParseTime(existing.At)
		if err == nil && now.Sub(at) < ClaimTTLSeconds*time.Second && now.Sub(at) >= 0 {
			return existing.Nonce, false // another process owns it right now
		}
		// Stale or malformed claim: retake, keeping the original nonce when
		// it is ours to reuse (crash between send and save).
		if existing.Nonce != "" {
			nonce = existing.Nonce
		}
	}
	t.Claims[key] = Claim{Nonce: nonce, At: now.UTC().Format(time.RFC3339)}
	return nonce, true
}

// ReleaseClaim drops the claim once the action is durably recorded.
func (t *Task) ReleaseClaim(key string) {
	delete(t.Claims, key)
	if len(t.Claims) == 0 {
		t.Claims = nil
	}
}

// ClaimHeld reports whether a fresh claim blocks this action.
func (t *Task) ClaimHeld(key string, now time.Time) bool {
	existing, held := t.Claims[key]
	if !held {
		return false
	}
	at, err := ParseTime(existing.At)
	if err != nil {
		return false
	}
	delta := now.Sub(at)
	return delta >= 0 && delta < ClaimTTLSeconds*time.Second
}
