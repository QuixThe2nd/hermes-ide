package renamememory

import (
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"syscall"
	"time"
)

const stateVersion = 1

// Status is where a profile stands. The settled ones are final: no later
// start, update or concurrent gateway may schedule another run.
type Status string

const (
	// StatusFresh is written by hermes_cli/rename_memory.py for a home that
	// was created after the rename and so never learned the old name.
	StatusFresh     Status = "fresh"
	StatusScheduled Status = "scheduled"
	StatusRetry     Status = "retry"
	StatusDone      Status = "done"
	StatusFailed    Status = "failed"
	// StatusRemoved means someone deleted the job before it was due.
	StatusRemoved Status = "removed"
)

func (s Status) settled() bool {
	switch s {
	case StatusFresh, StatusDone, StatusFailed, StatusRemoved:
		return true
	}
	return false
}

// State is <home>/mesmer_rename/state.json. It is the only once-per-profile
// record: cron prunes finished jobs, so their absence proves nothing.
type State struct {
	Version     int       `json:"version"`
	Status      Status    `json:"status"`
	Attempts    int       `json:"attempts,omitempty"`
	JobName     string    `json:"job_name,omitempty"`
	JobID       string    `json:"job_id,omitempty"`
	ScheduledAt time.Time `json:"scheduled_at,omitzero"`
	NotBefore   time.Time `json:"not_before,omitzero"`
	Backups     []string  `json:"backups,omitempty"`
	Error       string    `json:"error,omitempty"`
	UpdatedAt   time.Time `json:"updated_at,omitzero"`
}

func stateDir(home string) string  { return filepath.Join(home, "mesmer_rename") }
func statePath(home string) string { return filepath.Join(stateDir(home), "state.json") }

// loadState treats only a missing file as "not started". Anything unreadable
// or unknown is an error, because guessing could start a second run.
func loadState(home string) (State, error) {
	raw, err := os.ReadFile(statePath(home))
	if errors.Is(err, fs.ErrNotExist) {
		return State{Version: stateVersion}, nil
	}
	if err != nil {
		return State{}, err
	}
	var st State
	if err := json.Unmarshal(raw, &st); err != nil {
		return State{}, fmt.Errorf("parsing %s: %w", statePath(home), err)
	}
	known := st.Status.settled() || st.Status == StatusScheduled || st.Status == StatusRetry
	if st.Version != stateVersion || !known {
		return State{}, fmt.Errorf("%s has unknown version %d or status %q", statePath(home), st.Version, st.Status)
	}
	return st, nil
}

func saveState(home string, st State) error {
	raw, err := json.MarshalIndent(st, "", "  ")
	if err != nil {
		return err
	}
	staging := statePath(home) + ".tmp"
	if err := os.Remove(staging); err != nil && !errors.Is(err, fs.ErrNotExist) {
		return err
	}
	if err := writePrivate(staging, append(raw, '\n')); err != nil {
		return err
	}
	return os.Rename(staging, statePath(home))
}

// writePrivate creates path for its owner only and syncs it. It refuses to
// reuse an existing file, whose mode and target it would inherit.
func writePrivate(path string, data []byte) error {
	f, err := os.OpenFile(path, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0o600)
	if err != nil {
		return err
	}
	_, err = f.Write(data)
	return errors.Join(err, f.Sync(), f.Close())
}

// withLock serializes gateways that overlap during a restart. The kernel
// drops the lock if the holder dies, so it cannot go stale.
func withLock(home string, fn func() error) error {
	// Not MkdirAll: a profile deleted a moment ago must stay deleted.
	if err := os.Mkdir(stateDir(home), 0o700); err != nil && !errors.Is(err, fs.ErrExist) {
		return err
	}
	f, err := os.OpenFile(filepath.Join(stateDir(home), "lock"), os.O_RDWR|os.O_CREATE, 0o600)
	if err != nil {
		return err
	}
	defer f.Close()
	if err := syscall.Flock(int(f.Fd()), syscall.LOCK_EX); err != nil {
		return fmt.Errorf("locking %s: %w", f.Name(), err)
	}
	return fn()
}
