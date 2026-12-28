// Package renamememory gives each existing profile one agent run that updates
// its memories after Hermes IDE became Mesmer. It owns the once-per-profile
// record, the backup, the retry limit and the agent's instructions. The
// gateway (gateway/rename_memory.py) supplies facts about the profile and
// creates the one-shot cron job this package describes.
package renamememory

import (
	"fmt"
	"time"
)

const (
	maxAttempts = 3
	// startDelay leaves time to notice and delete the job, and lets the
	// messaging platforms connect. It stays short because edits made after
	// the backup are not in it.
	startDelay = time.Minute
	// creationTimeout is how long another gateway may take between recording
	// an attempt here and creating its job.
	creationTimeout = 10 * time.Minute
)

// retryDelays is the wait after each failed attempt but the last.
var retryDelays = [maxAttempts - 1]time.Duration{15 * time.Minute, 2 * time.Hour}

// Request is what the gateway knows about one profile it serves.
type Request struct {
	Home     string   `json:"home"`
	Profile  string   `json:"profile"`
	Toolsets []string `json:"toolsets"`
	Deliver  string   `json:"deliver"`
	Run      Run      `json:"run"`
}

// Run is what cron knows about the job of one attempt.
type Run struct {
	// JobName and JobID say which job this describes, as read from the state
	// file before the lock was taken.
	JobName string `json:"job_name"`
	JobID   string `json:"job_id"`
	// Job is "pending" (scheduled or running), "finished", "expired" (cron
	// dropped it because it was due while no gateway ran) or "missing".
	Job string `json:"job"`
	// Execution is the job's latest status in cron's ledger, or empty.
	Execution string `json:"execution"`
	Error     string `json:"error"`
}

// Verdict tells the gateway what to do next.
type Verdict struct {
	// Settled means this gateway need not ask about the profile again.
	Settled bool `json:"settled"`
	// Job, when present, must be created now.
	Job *Job `json:"job,omitempty"`
	// Notice is a line for the gateway log.
	Notice string `json:"notice,omitempty"`
}

// Job holds arguments for cron.jobs.create_job.
type Job struct {
	Name            string   `json:"name"`
	Prompt          string   `json:"prompt"`
	Schedule        string   `json:"schedule"`
	Deliver         string   `json:"deliver"`
	FailureDeliver  *string  `json:"failure_deliver"`
	EnabledToolsets []string `json:"enabled_toolsets"`
}

// Plan moves one profile forward and records the step before returning it, so
// a crash can lose an attempt but never repeat one.
func Plan(req Request, now time.Time) (Verdict, error) {
	if req.Home == "" || req.Profile == "" || req.Deliver == "" {
		return Verdict{}, fmt.Errorf("home, profile and deliver are required")
	}
	var v Verdict
	err := withLock(req.Home, func() error {
		st, err := loadState(req.Home)
		if err != nil {
			return err
		}
		v, err = step(req, st, now)
		return err
	})
	if err != nil {
		return Verdict{}, err
	}
	return v, nil
}

func step(req Request, st State, now time.Time) (Verdict, error) {
	switch {
	case st.Status.settled():
		return Verdict{Settled: true}, nil
	case st.Status == StatusScheduled:
		return checkRun(req, st, now)
	case now.Before(st.NotBefore):
		return Verdict{}, nil
	case len(req.Toolsets) == 0:
		return Verdict{Settled: true, Notice: "the profile allows scheduled jobs no memory, skill or file tools"}, nil
	}
	return start(req, st, now)
}

func start(req Request, st State, now time.Time) (Verdict, error) {
	st.Attempts++
	backup, err := backUp(req.Home, st.Attempts, now)
	if err != nil {
		return fail(req, st, now, fmt.Sprintf("backup failed, so the agent was not started: %v", err))
	}
	st.Status = StatusScheduled
	st.Backups = append(st.Backups, backup)
	st.JobName = fmt.Sprintf("Mesmer rename: update memories (attempt %d of %d)", st.Attempts, maxAttempts)
	st.JobID = ""
	st.ScheduledAt = now.UTC()
	if err := save(req.Home, st, now); err != nil {
		return Verdict{}, err
	}
	job := &Job{
		Name:            st.JobName,
		Prompt:          prompt(req.Profile, req.Home, st.Backups),
		Schedule:        now.Add(startDelay).UTC().Format(time.RFC3339),
		Deliver:         req.Deliver,
		EnabledToolsets: append(append([]string{}, req.Toolsets...), "no_mcp"),
	}
	if st.Attempts < maxAttempts {
		// Only the last failure is worth a message; the others are retried.
		local := "local"
		job.FailureDeliver = &local
	}
	return Verdict{Job: job}, nil
}

// checkRun settles or retries the current attempt once cron knows its result.
func checkRun(req Request, st State, now time.Time) (Verdict, error) {
	run := req.Run
	if run.JobName != st.JobName || (st.JobID != "" && run.JobID != st.JobID) {
		return Verdict{}, nil // another gateway moved on meanwhile; look again next time
	}
	if st.JobID != run.JobID {
		st.JobID = run.JobID
		if err := save(req.Home, st, now); err != nil {
			return Verdict{}, err
		}
	}
	switch {
	case run.Execution == "completed":
		st.Status = StatusDone
		return Verdict{Settled: true}, save(req.Home, st, now)
	case run.Job == "pending", run.Execution == "claimed", run.Execution == "running":
		return Verdict{}, nil
	case run.Execution != "", run.Job == "finished":
		return fail(req, st, now, "the run failed: "+run.Error)
	case run.Job == "expired":
		return fail(req, st, now, "the gateway was not running when the job was due")
	case st.JobID != "":
		st.Status = StatusRemoved
		return Verdict{Settled: true, Notice: "the job was deleted before it ran, so it will not be created again"},
			save(req.Home, st, now)
	case now.Sub(st.ScheduledAt) < creationTimeout:
		return Verdict{}, nil
	}
	return fail(req, st, now, "the job was never created")
}

func fail(req Request, st State, now time.Time, reason string) (Verdict, error) {
	st.Error = reason
	if st.Attempts >= maxAttempts {
		st.Status = StatusFailed
		return Verdict{Settled: true, Notice: fmt.Sprintf("gave up after %d attempts: %s", st.Attempts, reason)},
			save(req.Home, st, now)
	}
	st.Status = StatusRetry
	st.NotBefore = now.Add(retryDelays[st.Attempts-1]).UTC()
	return Verdict{Notice: fmt.Sprintf("attempt %d of %d failed, next try after %s: %s",
		st.Attempts, maxAttempts, st.NotBefore.Format(time.RFC3339), reason)}, save(req.Home, st, now)
}

func save(home string, st State, now time.Time) error {
	st.UpdatedAt = now.UTC()
	return saveState(home, st)
}
