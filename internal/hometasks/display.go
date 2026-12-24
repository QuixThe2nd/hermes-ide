package hometasks

import (
	"errors"
	"slices"
)

// Parts of a display, as keyed in Task.Shown.
const (
	showTag     = "tag"
	showStarter = "starter"
	showPost    = "post"
	showTitle   = "title"
)

// displayClaim never blocks a close: an edit that lands late is harmless.
const displayClaim = "display"

type displayPart struct {
	key, want string // want is compared with Task.Shown[key]
	send      func() error
}

// displayParts lists what Discord should show for a task. The title part
// tracks the title alone: Discord strictly rate-limits renames, so a state
// change must never cost one.
func (e *Env) displayParts(t *Task) []displayPart {
	client := e.discord()
	message := func(key, channelID, messageID, content string) displayPart {
		return displayPart{key, ActionNonce(messageID, content), func() error {
			err := client.EditMessage(channelID, messageID, content)
			if IsNotFound(err) {
				return nil // the user removed it; the thread still works
			}
			return err
		}}
	}
	var parts []displayPart
	if t.ChannelKind == ChannelKindForum {
		if ids := e.tagIDsFor(t); len(ids) > 0 {
			parts = append(parts, displayPart{showTag, ids[0], func() error {
				return client.SetAppliedTags(t.ThreadID, ids)
			}})
		}
	} else if t.StarterMessageID != "" {
		parts = append(parts, message(showStarter, t.ChannelID, t.StarterMessageID, StarterMessage(t)))
	}
	if t.FirstMessageID != "" {
		parts = append(parts, message(showPost, t.ThreadID, t.FirstMessageID, FirstPost(t)))
	}
	return append(parts, displayPart{showTitle, t.Title, func() error {
		if t.Shown[showTitle] == "" {
			// Unknown, not necessarily wrong. Look before spending a rename.
			thread, err := client.GetChannel(t.ThreadID)
			if err != nil || namesTask(thread.Name, t) {
				return err
			}
		}
		return client.RenameThread(t.ThreadID, ThreadName(t))
	}})
}

// namesTask accepts any state label: names keep the one they were set with.
func namesTask(name string, t *Task) bool {
	return slices.ContainsFunc([]string{StateOpen, StateNeedsYou, StateBroken}, func(state string) bool {
		named := *t
		named.State = state
		return ThreadName(&named) == name
	})
}

// markShown records parts of drawn, the version Discord confirmed. The live
// record may have moved on since; the difference is then still owed.
func (e *Env) markShown(live, drawn *Task, keys ...string) {
	if live.Shown == nil {
		live.Shown = map[string]string{}
	}
	for _, part := range e.displayParts(drawn) {
		if slices.Contains(keys, part.key) {
			live.Shown[part.key] = part.want
		}
	}
}

// syncDisplay sends whatever Discord does not show yet. It is the only path
// that edits an existing display, and never holds the store lock while
// sending. A refused part stays owed, so the next tick retries it.
func (e *Env) syncDisplay(taskID string) error {
	var task Task
	var owed []displayPart
	if err := WithStore(e.Home, func(s *Store) (bool, error) {
		t := s.FindByID(taskID)
		if t == nil || !t.Open() || t.PendingClose != "" || !displayComplete(t) {
			return false, nil
		}
		task = *t
		for _, part := range e.displayParts(&task) {
			if t.Shown[part.key] != part.want {
				owed = append(owed, part)
			}
		}
		if len(owed) == 0 {
			return false, nil
		}
		if _, ok := t.AcquireClaim(displayClaim, e.now()); !ok {
			owed = nil // its owner re-reads nothing; the next tick compares again
		}
		return owed != nil, nil
	}); err != nil || len(owed) == 0 {
		return err
	}
	var failures []error
	var sent []string
	for _, part := range owed {
		err := part.send()
		switch {
		case err == nil:
			sent = append(sent, part.key)
		case IsNotFound(err), IsArchived(err), IsRateLimited(err):
			// Expected: the tick recreates or reopens the thread, or waits.
		default:
			failures = append(failures, err)
		}
	}
	return errors.Join(append(failures, WithStore(e.Home, func(s *Store) (bool, error) {
		t := s.FindByID(taskID)
		if t == nil {
			return false, nil
		}
		t.ReleaseClaim(displayClaim)
		if t.ThreadID == task.ThreadID {
			e.markShown(t, &task, sent...)
		}
		return true, nil
	}))...)
}
