package hometasks

import (
	"cmp"
	"errors"
	"fmt"
	"maps"
	"slices"
	"strings"
)

// Parts of a display, as keyed in Task.Shown.
const (
	showTag     = "tag"
	showStarter = "starter"
	showPost    = "post"
	showTitle   = "title"
)

// displayClaim does not block a close, but showOutcome waits for its owner:
// an edit that lands after the close would bring the open state back.
const displayClaim = "display"

type displayPart struct {
	key, want string // want is compared with Task.Shown[key]
	send      func() error
}

// displayParts lists what Discord should show for a task. The thread's name
// shows no state: Discord strictly rate-limits renames, so a state change must
// never cost one.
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
		// No tag has to be sent too: a closed task has none, and one this
		// forum does not have yet must not leave an older state's tag behind.
		ids := e.tagIDsFor(t)
		parts = append(parts, displayPart{showTag, cmp.Or(strings.Join(ids, ","), "none"), func() error {
			return client.SetAppliedTags(t.ThreadID, ids)
		}})
	} else if t.StarterMessageID != "" {
		parts = append(parts, message(showStarter, t.ChannelID, t.StarterMessageID, StarterMessage(t)))
	}
	if t.FirstMessageID != "" {
		parts = append(parts, message(showPost, t.ThreadID, t.FirstMessageID, FirstPost(t)))
	}
	name := ThreadName(t)
	return append(parts, displayPart{showTitle, ActionNonce(t.ID, name), func() error {
		if older := namedByOlderBuild(t); older || t.Shown[showTitle] == "" {
			// Not necessarily wrong. Look before spending a rename.
			thread, err := client.GetChannel(t.ThreadID)
			if err != nil || thread.Name == name || older && !endsInState(thread.Name) {
				return err
			}
		}
		return client.RenameThread(t.ThreadID, name)
	}})
}

// namedByOlderBuild reports whether the last confirmed name came from a build
// that put the state in it. Those builds recorded the bare title as shown.
func namedByOlderBuild(t *Task) bool { return t.Shown[showTitle] == t.Title }

// endsInState accepts any state: such a name kept the one it was set with. The
// user chose a name that ends otherwise.
func endsInState(name string) bool {
	for _, looks := range []map[string]look{typeLooks, stateLooks} {
		for _, state := range looks {
			if strings.HasSuffix(name, " · "+state.label) {
				return true
			}
		}
	}
	return false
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

// owedParts lists what Discord does not show yet.
func (e *Env) owedParts(t *Task) []displayPart {
	return slices.DeleteFunc(e.displayParts(t), func(part displayPart) bool {
		return t.Shown[part.key] == part.want
	})
}

// startSending returns t as it is drawn now, and what to send for it. An edit
// can reach Discord even if its answer is lost or this process dies, so until
// it is confirmed nothing is known of those parts. The caller saves that
// before it sends them. An older build's name stays on record as such: it is
// looked at before every try.
func (e *Env) startSending(t *Task, except ...string) (*Task, []displayPart) {
	drawn := *t // keeps what was confirmed before
	owed := slices.DeleteFunc(e.owedParts(&drawn), func(part displayPart) bool {
		return slices.Contains(except, part.key)
	})
	t.Shown = maps.Clone(t.Shown)
	for _, part := range owed {
		if part.key != showTitle || !namedByOlderBuild(&drawn) {
			delete(t.Shown, part.key)
		}
	}
	return &drawn, owed
}

// sendParts returns the parts Discord confirmed. Expected refusals are left
// out of the error.
func sendParts(parts []displayPart, expected func(error) bool) (sent []string, failed error) {
	for _, part := range parts {
		if err := part.send(); err == nil {
			sent = append(sent, part.key)
		} else if !expected(err) {
			failed = errors.Join(failed, err)
		}
	}
	return sent, failed
}

// syncDisplay sends whatever Discord does not show yet for an open task, and
// never holds the store lock while sending. A refused part stays owed, so the
// next tick retries it.
func (e *Env) syncDisplay(taskID string) error {
	var task *Task
	var owed []displayPart
	if err := WithStore(e.Home, func(s *Store) (bool, error) {
		t := s.FindByID(taskID)
		if t == nil || !t.Open() || t.PendingClose != "" || !displayComplete(t) {
			return false, nil
		}
		if task, owed = e.startSending(t); len(owed) == 0 {
			return false, nil
		}
		if _, ok := t.AcquireClaim(displayClaim, e.now()); !ok {
			owed = nil // its owner re-reads nothing; the next tick compares again
		}
		return owed != nil, nil
	}); err != nil || len(owed) == 0 {
		return err
	}
	sent, failed := sendParts(owed, func(err error) bool {
		// The tick recreates or reopens the thread, or waits.
		return IsNotFound(err) || IsArchived(err) || IsRateLimited(err)
	})
	return errors.Join(failed, WithStore(e.Home, func(s *Store) (bool, error) {
		t := s.FindByID(taskID)
		if t == nil {
			return false, nil
		}
		t.ReleaseClaim(displayClaim)
		if t.ThreadID == task.ThreadID {
			e.markShown(t, task, sent...)
		}
		return true, nil
	}))
}

// closeDisplayTries bounds how often a failing display may delay a close.
const closeDisplayTries = 3

// showOutcome updates the display of a closing task before its thread is
// archived, because Discord refuses edits afterwards. The outcome is posted by
// then. If the display keeps failing, the close goes on without it. reopen is
// for a thread that may be archived already.
func (e *Env) showOutcome(t *Task, reopen bool) error {
	var task *Task
	var owed []displayPart
	if err := WithStore(e.Home, func(s *Store) (bool, error) {
		live := s.FindByID(t.ID)
		if live == nil || live.PendingClose != t.PendingClose || live.ThreadID != t.ThreadID {
			return false, errCloseBusy
		}
		if live.CloseTries >= closeDisplayTries {
			return false, nil
		}
		// The name does not show the state, and Discord may refuse it for minutes.
		task, owed = e.startSending(live, showTitle)
		if len(owed) > 0 && live.ClaimHeld(displayClaim, e.now()) {
			return false, errCloseBusy // nothing is sent, so this is no try
		}
		return len(owed) > 0, nil
	}); err != nil || len(owed) == 0 {
		return err
	}
	if client := e.discord(); !client.Deadline.IsZero() && !client.clock().Before(client.Deadline) {
		return errf("out of time; the next check shows the outcome and closes the thread") // no try either
	}
	var sent []string
	var failed error
	if reopen {
		failed = e.discord().ArchiveThread(task.ThreadID, false)
	}
	if failed == nil {
		sent, failed = sendParts(owed, IsNotFound) // archiving reports a vanished thread
	}
	if err := WithStore(e.Home, func(s *Store) (bool, error) {
		live := s.FindByID(task.ID)
		if live == nil || live.ThreadID != task.ThreadID {
			return false, errCloseBusy
		}
		e.markShown(live, task, sent...)
		if failed != nil {
			live.CloseTries++
		}
		return true, nil
	}); err != nil {
		return err
	}
	if failed == nil || task.CloseTries == closeDisplayTries-1 {
		return nil
	}
	return fmt.Errorf("the outcome is posted, but the task's display is not updated; the next check closes the thread: %w", failed)
}
