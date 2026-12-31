// Package hometasks is the single owner of the tracked-task feature's

// records, state transitions, job-health decisions, message text, and task
// Discord calls.
//
// A tracked task is a user-visible "remind me / keep track of this / tell me
// when it's done" record. The saved record under the profile's HERMES_HOME is
// the source of truth; the Discord thread only displays it. The Python side
// (plugins/home_server/tasks.py) owns plugin registration, cron store access,
// session seeding, and channel provisioning; everything else lives here so
// there is exactly one copy of the rules.
//
// Invariants encoded here:
//
//   - Every open task has a wake: a due time, a linked cron job (owned or
//     pre-existing), or a check-by time. ValidateCreate refuses anything
//     else; there is no path that persists a wakeless task.
//   - Deleting or archiving a Discord thread never loses a task: the store
//     is authoritative, and Tick recreates or reopens threads from it.
//   - A reminder posts exactly once per due instance, even across concurrent
//     gateway processes and a crash between send and save: a durable claim in
//     the store serialises processes, and the deterministic Discord nonce
//     (enforce_nonce) plus a nonce-scan self-heal make the send idempotent.
//   - A corrupt store is reported and preserved, never silently replaced
//     with an empty one (CorruptError).
package hometasks

import (
	"crypto/rand"
	"encoding/hex"
	"fmt"
	"maps"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"time"
)

// Task types.
const (
	TypeReminder = "reminder"
	TypeWaiting  = "waiting"
	TypeWorking  = "working" // the agent does the work itself, see working.go
)

// Task states. "creating" is the pre-persist phase of Create: a task that
// crashed mid-creation stays "creating" until Tick resumes it, so a retry
// adopts the partially-created Discord objects instead of duplicating them.
const (
	StateCreating = "creating"
	StateOpen     = "open"
	StateNeedsYou = "needs_you"
	StateBroken   = "broken"
	StateDone     = "done"
	StateDropped  = "dropped"
)

// Wake kinds — exactly one per task.
const (
	WakeDue         = "due"          // DueAt (+ optional RepeatEverySeconds)
	WakeJob         = "job"          // cron job created by this feature
	WakeExistingJob = "existing_job" // cron job the user already had
	WakeCheckBy     = "check_by"     // human checkpoint time, or when a working task should finish
)

// Forum tag names, created on the tasks forum channel and applied to threads
// to show state. Text-mode channels have no tags; the starter message shows
// state instead.
const (
	TagReminder = "Reminder"
	TagWaiting  = "Waiting on someone"
	TagWorking  = "Working"
	TagNeedsYou = "Needs you"
	TagBroken   = "Broken"
)

// ForumTagNames is the canonical required-tag set, in display order.
var ForumTagNames = []string{TagReminder, TagWaiting, TagWorking, TagNeedsYou, TagBroken}

// Discord channel kinds this feature deals with.
const (
	ChannelKindText  = 0
	ChannelKindForum = 15
)

// Timing knobs. OverdueGrace is how far a linked job's next_run_at may lag
// before the job counts as wedged; LateAfter is how far past its due instant
// a reminder may post before it is marked late (i.e. posted after downtime);
// ClaimTTL is how long a durable claim blocks another process before the
// action may be retried (the nonce makes the retry safe).
// overdueChecks is how many checks may find a job late before a scheduler that
// shows no sign of having run since then counts as one that never will.
const (
	OverdueGraceSeconds = 900  // 15 minutes
	LateAfterSeconds    = 300  // 5 minutes
	ClaimTTLSeconds     = 900  // 15 minutes
	ThreadAutoArchive   = 4320 // 3 days, matching hermes_starts threads
	overdueChecks       = 5
)

// errf is the package's single error constructor.
func errf(format string, args ...any) error {
	return fmt.Errorf("hometasks: "+format, args...)
}

// Wake is the one condition that will wake an open task.
type Wake struct {
	Kind string `json:"kind"`
	// WakeDue: RFC3339 due instant; RepeatEverySeconds > 0 repeats.
	DueAt              string `json:"due_at,omitempty"`
	RepeatEverySeconds int64  `json:"repeat_every_seconds,omitempty"`
	// WakeJob / WakeExistingJob: cron job id; JobOwned marks jobs this
	// feature created (only those are removed on finish/drop).
	JobID      string `json:"job_id,omitempty"`
	JobOwned   bool   `json:"job_owned,omitempty"`
	JobRemoved bool   `json:"job_removed,omitempty"`
	// WakeJob setup inputs. Prompt is kept, because the job's text is composed
	// again whenever the task changes; the others go once the job is active.
	Prompt   string `json:"prompt,omitempty"`
	Schedule string `json:"schedule,omitempty"`
	SetupKey string `json:"setup_key,omitempty"`
	// PromptKeys identify the texts the job may hold, each saved before the
	// cron store is written. Any other text is PromptEdited and left alone.
	PromptKeys   []string `json:"prompt_keys,omitempty"`
	PromptEdited bool     `json:"prompt_edited,omitempty"`
	// WakeCheckBy: RFC3339 checkpoint after which the task needs the user, or
	// for a working task when the agent expects to finish.
	CheckBy string `json:"check_by,omitempty"`
}

// CreateInput is everything Create needs that is not Discord-derived.
type CreateInput struct {
	ID            string `json:"id,omitempty"` // pre-minted via NextID
	Title         string `json:"title"`
	Type          string `json:"type"`
	What          string `json:"what"`
	HearBack      string `json:"hear_back"`
	StopCondition string `json:"stop_condition"`
	SourceLink    string `json:"source_link,omitempty"`
	Progress      string `json:"progress,omitempty"` // working tasks only
	Wake          Wake   `json:"wake"`
	OwnerID       string `json:"owner_id,omitempty"`
}

// ValidateCreate enforces the create contract, most importantly invariant 2:
// a task with no wake is refused with a clear error.
func ValidateCreate(in CreateInput) error {
	if strings.TrimSpace(in.Title) == "" {
		return errf("create refused: title is required")
	}
	if _, known := typeLooks[in.Type]; !known {
		return errf("create refused: unknown type %q; use one of: %s", in.Type,
			strings.Join(slices.Sorted(maps.Keys(typeLooks)), ", "))
	}
	if strings.TrimSpace(in.What) == "" {
		return errf("create refused: what is required (what is being tracked)")
	}
	if strings.TrimSpace(in.HearBack) == "" {
		return errf("create refused: hear_back is required (when the user will hear back)")
	}
	if strings.TrimSpace(in.StopCondition) == "" {
		return errf("create refused: stop_condition is required (when tracking ends)")
	}
	if err := checkWorking(in); err != nil {
		return err
	}
	switch in.Wake.Kind {
	case WakeDue:
		if _, err := ParseTime(in.Wake.DueAt); err != nil {
			return errf("create refused: due wake needs a valid due_at time: %v", err)
		}
		if err := checkRepeat(in.Wake.RepeatEverySeconds); err != nil {
			return errf("create refused: %v", err)
		}
	case WakeJob:
		// JobID may still be empty at record time (the job is created after
		// the thread exists so its delivery can target the thread). ReadArgs
		// and the bridge checked the prompt and schedule before this call.
	case WakeExistingJob:
		if in.Wake.JobID == "" {
			return errf("create refused: existing_job wake needs a job_id")
		}
	case WakeCheckBy:
		if _, err := ParseTime(in.Wake.CheckBy); err != nil {
			return errf("create refused: check_by wake needs a valid time: %v", err)
		}
	case "":
		return errf("create refused: a wake is required — give a due time, a new cron job, " +
			"an existing cron job id, or a check-by time")
	default:
		return errf("create refused: unknown wake kind %q", in.Wake.Kind)
	}
	return nil
}

const (
	maxDuration = time.Duration(1<<63 - 1)
	// minRepeat is how often the gateway checks tasks, in seconds.
	minRepeat = 60
)

// checkRepeat judges a requested repeat interval; 0 means no repeat. Tasks
// saved with a shorter one keep it and get one reminder per check.
func checkRepeat(seconds int64) error {
	if seconds != 0 && (seconds < minRepeat || seconds > int64(maxDuration/time.Second)) {
		return fmt.Errorf("repeat interval must be 0 (no repeat) or at least %d seconds, because reminders "+
			"are checked once a minute, and at most %d; got %d", minRepeat, int64(maxDuration/time.Second), seconds)
	}
	return nil
}

// time.Parse also accepts single-digit hours, comma fractions, truncated
// subnanoseconds and out-of-range zone offsets that normalize silently.
var timestamp = regexp.MustCompile(`^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d{1,9})?(Z|[+-]([01]\d|2[0-3]):[0-5]\d)$`)

// ParseTime parses the RFC3339 timestamps the store carries.
func ParseTime(value string) (time.Time, error) {
	if value == "" {
		return time.Time{}, errf("empty timestamp")
	}
	t, err := time.Parse(time.RFC3339, value)
	if err != nil || !timestamp.MatchString(value) || t.Year() < 1 || t.UTC().Year() < 1 || t.UTC().Year() > 9999 {
		return time.Time{}, errf("bad timestamp %q (want RFC3339)", value)
	}
	return t, nil
}

// ParseDueTime accepts RFC3339 or a short relative duration ("30m", "2h",
// "1d") meaning "from now", so the model can phrase a due time naturally.
func ParseDueTime(value string, now time.Time) (time.Time, error) {
	if t, err := ParseTime(value); err == nil {
		return t, nil
	}
	d, err := ParseDuration(value)
	if err != nil {
		return time.Time{}, errf("bad time %q (want RFC3339 or a duration like 30m/2h/1d)", value)
	}
	at := now.Add(d).UTC()
	if at.Year() < 1 || at.Year() > 9999 {
		return time.Time{}, errf("time out of range")
	}
	return at, nil
}

// ParseDuration parses Go durations plus "d" for days.
func ParseDuration(value string) (time.Duration, error) {
	if value == "" {
		return 0, errf("empty duration")
	}
	if n := len(value); n > 1 && value[n-1] == 'd' {
		days, err := strconv.ParseUint(value[:n-1], 10, 64)
		if err != nil || days > uint64(maxDuration/(24*time.Hour)) {
			return 0, errf("bad duration %q", value)
		}
		return time.Duration(days) * 24 * time.Hour, nil
	}
	d, err := time.ParseDuration(value)
	if err != nil || d < 0 {
		return 0, errf("bad duration %q", value)
	}
	return d, nil
}

// NextID mints a random task id. Collision is checked against the store at
// create time; the id is minted ahead of creation so a linked cron job's
// prompt can carry it.
func NextID() string {
	var b [8]byte
	if _, err := rand.Read(b[:]); err != nil {
		// crypto/rand failure is a broken system; fall back to time so the
		// error surfaces as a duplicate-id refusal rather than a panic.
		return fmt.Sprintf("t%x", time.Now().UnixNano())
	}
	return "t" + hex.EncodeToString(b[:])
}
