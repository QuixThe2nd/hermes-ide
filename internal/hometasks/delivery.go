package hometasks

import (
	"fmt"
	"slices"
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

// postOnce posts one action.
// The caller commits the watermark and releases the claim together.
func (e *Env) postOnce(task *Task, key, body string, pending func(*Task) bool) (delivery, error) {
	delivered, fresh, err := e.postTogether(task, []string{key},
		func([]string) string { return body }, func(t *Task, _ string) bool { return pending(t) })
	switch {
	case len(delivered) == 0:
		return skipped, err
	case fresh:
		return posted, err
	}
	return recovered, err
}

// postTogether posts one message for several actions, each with its own claim
// and its own proof in the message. It returns the actions that are known to
// be in the thread, and whether it has just posted any of them.
//
// Only an owner may act on a history miss, and only after claiming. A
// contender can still confirm a crashed sender's post before its TTL.
// The caller commits the watermarks and releases the claims together.
func (e *Env) postTogether(task *Task, keys []string, body func(keys []string) string,
	pending func(t *Task, key string) bool) (delivered []string, fresh bool, err error) {
	if task.OwnerID == "" {
		return nil, false, errOwnerPending
	}
	var eligible, claimed []string
	err = WithStore(e.Home, func(s *Store) (bool, error) {
		t := s.FindByID(task.ID)
		if t == nil || !t.Open() || t.PendingClose != "" || t.ThreadID != task.ThreadID || !displayComplete(t) {
			return false, nil
		}
		for _, key := range keys {
			if !pending(t, key) {
				continue
			}
			eligible = append(eligible, key)
			if _, ok := t.AcquireClaim(key, e.now()); ok {
				claimed = append(claimed, key)
			}
		}
		return len(claimed) > 0, nil
	})
	if err != nil || len(eligible) == 0 {
		return nil, false, err
	}
	client := e.discord()
	nonces := make([]string, len(eligible))
	for i, key := range eligible {
		nonces[i] = ActionNonce(task.ID, key)
	}
	found, err := client.messagesWithNonces(task.ThreadID, nonces)
	if err != nil {
		e.releaseClaim(task.ID, claimed...)
		return nil, false, fmt.Errorf("history: %w", err)
	}
	var owed, owedNonces []string
	for i, key := range eligible {
		if found[nonces[i]] != "" {
			delivered = append(delivered, key)
		} else if slices.Contains(claimed, key) {
			owed, owedNonces = append(owed, key), append(owedNonces, nonces[i])
		}
	}
	if len(owed) == 0 {
		return delivered, false, nil
	}
	msg, err := client.post(task.ThreadID, body(owed), owedNonces, task.OwnerID)
	if err != nil {
		e.releaseClaim(task.ID, owed...)
		return delivered, false, fmt.Errorf("post: %w", err)
	}
	var missed []string
	markers := leadingMarkers(msg.Content)
	for i, key := range owed {
		if i == 0 || slices.Contains(markers, deliveryMarker(owedNonces[i])) {
			delivered = append(delivered, key)
		} else {
			missed = append(missed, key) // Discord returned an earlier message
		}
	}
	e.releaseClaim(task.ID, missed...)
	return delivered, true, nil
}
