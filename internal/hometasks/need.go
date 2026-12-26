package hometasks

import (
	"fmt"
	"strings"
	"time"
)

// Broken takes display priority, but clearing one condition must never
// acknowledge an independent request or checkpoint.
func (t *Task) syncOpenState() {
	if !t.Open() || t.State == StateCreating {
		return
	}
	switch {
	case t.FaultKey != "":
		t.State = StateBroken
	case t.NeedsYou != "" || (t.CheckByPinged && t.Type != TypeWorking):
		t.State = StateNeedsYou
	default:
		t.State = StateOpen
	}
}

func (t *Task) setNeed(message string) error {
	need := strings.TrimSpace(message)
	if message != "" && need == "" {
		return errf("needs_you requires a question or an empty string to clear it")
	}
	if need == "" && t.NeedsYou == "" && t.reminded() {
		t.ReminderAnswered = true // no question to clear, so it answers the reminder
	}
	if need != t.NeedsYou {
		t.ReleaseClaim(t.needClaim())
		t.NeedSequence++
		t.NeedsYou, t.NeedsYouLink, t.NeedsYouReply = need, "", ""
		t.NeedPinged = false
		t.syncOpenState()
	}
	return nil
}

func (t *Task) needClaim() string {
	return claimKey("need", fmt.Sprint(t.NeedSequence))
}

func (t *Task) needPending() bool {
	return t.NeedsYou != "" && !t.NeedPinged
}

// Update persists the request before sending. Tick retries the same
// generation if Discord or the caller dies before delivery is recorded.
func (e *Env) deliverNeed(task *Task) error {
	if !displayComplete(task) || task.State == StateCreating {
		return errf("task %s: request saved, waiting for thread", task.ID)
	}
	key := task.needClaim()
	ask := task.question()
	body := e.guided(task, OwnerPing(task.OwnerID)+"**Needs you:** "+ask.What, ask, 1)
	status, err := e.postOnce(task, key, body, func(t *Task) bool {
		return t.NeedSequence == task.NeedSequence && t.needPending() && t.ThreadID == task.ThreadID
	})
	if err != nil {
		return fmt.Errorf("task %s: request saved for retry: %w", task.ID, err)
	}
	return WithStore(e.Home, func(s *Store) (bool, error) {
		t := s.FindByID(task.ID)
		if t == nil || !t.Open() || t.NeedSequence != task.NeedSequence || t.ThreadID != task.ThreadID {
			return false, errf("task %s: request superseded", task.ID)
		}
		changed := status != skipped && !t.NeedPinged
		if changed {
			t.NeedPinged = true
			t.ReleaseClaim(key)
			t.UpdatedAt = e.now().UTC().Format(time.RFC3339)
		}
		*task = *t
		return changed, nil
	})
}
