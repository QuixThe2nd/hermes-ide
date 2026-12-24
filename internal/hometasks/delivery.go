package hometasks

import (
	"fmt"
	"time"
)

func movedTime(previous string, next time.Time) bool {
	old, err := ParseTime(previous)
	return err != nil || !old.Equal(next)
}

// Generation zero keeps the original nonce for pre-upgrade crash recovery.
// A move back to an earlier time is a new occurrence, not a retry.
func (t *Task) wakeClaim(key string) string {
	if t.WakeSequence == 0 {
		return key
	}
	return claimKey(key, fmt.Sprint(t.WakeSequence))
}

type delivery int

const (
	skipped delivery = iota
	posted
	recovered
)

var errOwnerPending = errf("owner lookup unavailable; retrying requires the bot owner's Discord ID")

// Only an owner may act on a history miss, and only after claiming. A
// contender can still confirm a crashed sender's post before its TTL.
// The caller commits the watermark and releases the claim together.
func (e *Env) postOnce(task *Task, key, body string, pending func(*Task) bool) (delivery, error) {
	if task.OwnerID == "" {
		return skipped, errOwnerPending
	}
	var eligible, claimed bool
	err := WithStore(e.Home, func(s *Store) (bool, error) {
		t := s.FindByID(task.ID)
		if t == nil || !t.Open() || t.PendingClose != "" || t.ThreadID != task.ThreadID || !pending(t) {
			return false, nil
		}
		eligible = true
		_, claimed = t.AcquireClaim(key, e.now())
		return claimed, nil
	})
	if err != nil || !eligible {
		return skipped, err
	}
	client := e.discord()
	nonce := ActionNonce(task.ID, key)
	if _, found, err := client.MessageWithNonce(task.ThreadID, nonce); err != nil {
		if claimed {
			e.releaseClaim(task.ID, key)
		}
		return skipped, fmt.Errorf("history: %w", err)
	} else if found {
		return recovered, nil
	}
	if !claimed {
		return skipped, nil
	}
	if _, err := client.PostMessage(task.ThreadID, body, nonce, task.OwnerID); err != nil {
		e.releaseClaim(task.ID, key)
		return skipped, fmt.Errorf("post: %w", err)
	}
	return posted, nil
}
