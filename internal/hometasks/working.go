package hometasks

import (
	"cmp"
	"fmt"
	"strings"
	"time"
)

// A working task is a job the agent does itself. Its check-by time is when the
// agent expects to finish. Passing it is the agent's lateness, not a request to
// the owner: the thread says so quietly, and only silence after it pings.

// stallAfter is how long the agent may stay silent about late work.
const stallAfter = time.Hour

// maxProgress keeps the progress line, like the title, from being clipped off.
const maxProgress = 200

// checkWorking refuses what a working task cannot have, and what only it can.
func checkWorking(in CreateInput) error {
	if in.Type != TypeWorking {
		if in.Progress != "" {
			return errf("create refused: progress is only for a working task, not a %s one", in.Type)
		}
		return nil
	}
	if in.Wake.Kind != WakeCheckBy {
		return errf("create refused: a working task needs a check_by wake, the time you expect to finish")
	}
	return nil
}

func oneLine(text string) string { return strings.Join(strings.Fields(text), " ") }

// reportWork records an update as a sign that the work goes on.
func (t *Task) reportWork(upd UpdateInput, now time.Time) error {
	if t.Type != TypeWorking {
		if upd.Progress != nil {
			return errf("updates: progress is only for a working task, not a %s one", t.Type)
		}
		return nil
	}
	if upd.Progress != nil {
		t.Progress = oneLine(*upd.Progress)
	}
	// It is no longer due, so no check would settle the claim of a crashed one.
	t.ReleaseClaim(t.wakeClaim("checkby"))
	t.ReportedAt = now.UTC().Format(time.RFC3339)
	t.Late = t.pastFinish(now)
	return nil
}

// pastFinish is only ever true for a working task: others are not late but due.
func (t *Task) pastFinish(now time.Time) bool {
	finish, err := ParseTime(t.Wake.CheckBy)
	return t.Type == TypeWorking && err == nil && !now.Before(finish)
}

// stallTime is when late work that nobody reported on counts as stalled.
func (t *Task) stallTime(finish time.Time) time.Time {
	if last, err := ParseTime(cmp.Or(t.ReportedAt, t.CreatedAt)); err == nil && last.After(finish) {
		finish = last
	}
	return finish.Add(stallAfter)
}

// checkWork saves that work became late, which its display then shows. A build
// that does not know this type may have marked the task as needing its owner.
func (e *Env) checkWork(task *Task, result *TickResult) {
	if task.Type != TypeWorking {
		return
	}
	err := WithStore(e.Home, func(s *Store) (bool, error) {
		t := s.FindByID(task.ID)
		if t == nil || !t.Open() || t.PendingClose != "" {
			return false, nil
		}
		late, state := t.Late, t.State
		t.Late = t.pastFinish(e.now())
		t.syncOpenState()
		if t.Late == late && t.State == state {
			return false, nil
		}
		t.UpdatedAt = e.now().UTC().Format(time.RFC3339)
		return true, nil
	})
	if err != nil {
		result.Errors = append(result.Errors, fmt.Sprintf("task %s: finish time: %v", task.ID, err))
	}
}

// workLines say when open work is expected to finish and where it stands.
func workLines(t *Task) string {
	if t.Type != TypeWorking || !t.Open() || t.PendingClose != "" {
		return ""
	}
	lines := "Expected to finish by "
	if t.Late {
		lines = "Running late: was expected to finish by "
	}
	lines += finishTime(t) + "\n"
	if t.Progress != "" {
		lines += "Progress: " + truncate(t.Progress, maxProgress, "…") + "\n"
	}
	return lines
}

func finishTime(t *Task) string {
	if finish, err := ParseTime(t.Wake.CheckBy); err == nil {
		return slotKey(finish)
	}
	return t.Wake.CheckBy
}

// StalledMessage is the ping about late work without a sign of life.
func StalledMessage(t *Task) string {
	return fmt.Sprintf("%s⚠️ **%s** may have stalled. I expected to finish it by %s, and there has been no update for an hour.\nReply here and I'll check on it.",
		OwnerPing(t.OwnerID), t.shortTitle(), finishTime(t))
}
