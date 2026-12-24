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

// postOnce scans before claiming: a live claim left by a crashed sender
// must not block recovery. Recheck eligibility under lock after the scan.
// The caller commits the watermark and releases the claim together.
func (e *Env) postOnce(task *Task, key, body string, pending func(*Task) bool) (delivery, error) {
	if task.OwnerID == "" {
		return skipped, errOwnerPending
	}
	client := e.discord()
	nonce := ActionNonce(task.ID, key)
	if _, found, err := client.MessageWithNonce(task.ThreadID, nonce); err != nil {
		return skipped, fmt.Errorf("history: %w", err)
	} else if found {
		return recovered, nil
	}
	claimed := false
	err := WithStore(e.Home, func(s *Store) (bool, error) {
		t := s.FindByID(task.ID)
		if t == nil || !t.Open() || t.PendingClose != "" || t.ThreadID != task.ThreadID || !pending(t) {
			return false, nil
		}
		_, claimed = t.AcquireClaim(key, e.now())
		return claimed, nil
	})
	if err != nil || !claimed {
		return skipped, err
	}
	if _, err := client.PostMessage(task.ThreadID, body, nonce); err != nil {
		e.releaseClaim(task.ID, key)
		return skipped, fmt.Errorf("post: %w", err)
	}
	return posted, nil
}
