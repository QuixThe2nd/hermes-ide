package hometasks

import (
	"cmp"
	"errors"
	"fmt"
	"slices"
	"time"
)

var errDisplayBusy = errf("display is being built by another process")

// ensureDisplay makes the Discord display of one task match its record:
// adopts a matching live thread (crash recovery), or
// creates the missing pieces step by step, persisting after each step so a
// crash mid-way resumes instead of restarting. All generations share one
// claim; a persisted display key distinguishes their message nonces.
//
// The caller must have verified the task has no live thread (create: never
// had one; repair: the old one 404'd).
func ensureDisplay(e *Env, taskID, claimKey string, preClaimed ...bool) error {
	client := e.discord()
	// held marks that THIS call owns the claim: the loop re-enters the
	// store after every Discord step, and per-step re-acquire would block
	// on our own fresh claim. A clean failure releases the claim at once
	// (no thread exists yet or its id is saved) so the next tick resumes
	// immediately; only a hard crash leaves it for the TTL. preClaimed is
	// set by callers (thread repair) that took the claim under their own
	// store transaction.
	held := len(preClaimed) > 0 && preClaimed[0]
	release := func() {
		if !held {
			return
		}
		held = false
		_ = WithStore(e.Home, func(s *Store) (bool, error) {
			if t := s.FindByID(taskID); t != nil {
				t.ReleaseClaim(claimKey)
				return true, nil
			}
			return false, nil
		})
	}
	save := func(apply func(*Task)) error {
		return WithStore(e.Home, func(s *Store) (bool, error) {
			t := s.FindByID(taskID)
			if t == nil {
				return false, errf("task %q not found", taskID)
			}
			apply(t)
			t.UpdatedAt = e.now().UTC().Format(time.RFC3339)
			return true, nil
		})
	}
	var task Task
	// A 404 on a saved part means the user deleted it, unless the channel
	// itself is gone. That needs reconciliation, not a second display.
	rebuild := func(gone error) error {
		if task.ThreadID == "" && task.StarterMessageID == "" {
			return gone
		}
		if _, err := client.GetChannel(task.ChannelID); err != nil {
			return err
		}
		return save(func(t *Task) {
			if t.ThreadID == task.ThreadID && t.StarterMessageID == task.StarterMessageID {
				t.resetDisplay(ChannelMeta{ID: t.ChannelID, Kind: t.ChannelKind})
			}
		})
	}
	step := func() (done bool, err error) {
		err = WithStore(e.Home, func(s *Store) (bool, error) {
			t := s.FindByID(taskID)
			if t == nil {
				return false, errf("task %q not found", taskID)
			}
			if !t.Open() || (!held && t.PendingClose != "") {
				return false, errDisplayBusy
			}
			if displayComplete(t) {
				task = *t
				return false, nil
			}
			if !held {
				_, ok := t.AcquireClaim(claimKey, e.now())
				if !ok {
					return false, errDisplayBusy
				}
			}
			task = *t
			return !held, nil // persist a fresh acquire; no-op save otherwise
		})
		if err != nil {
			return false, err
		}
		if displayComplete(&task) {
			release()
			return true, nil
		}
		held = true
		generation := task.DisplayKey
		if generation == "" {
			generation = claimKey
		}
		// Adoption first: a crash between the Discord create and our save
		// left a live thread we must reuse, not duplicate.
		name := ThreadName(&task)
		if task.ThreadID == "" {
			if task.ChannelKind == ChannelKindForum {
				threadID, firstID, err := e.findDisplay(&task)
				if err != nil {
					return false, err
				}
				created := threadID == ""
				if created {
					// Saved first: from here a crash or lost answer may leave a thread.
					if err := save(func(t *Task) { t.NoOrphan = false }); err != nil {
						return false, err
					}
					threadID, firstID, err = client.CreateForumThread(task.ChannelID, name, FirstPost(&task), e.tagIDsFor(&task))
					if isRejected(err) {
						return false, errors.Join(err, save(func(t *Task) { t.NoOrphan = true }))
					}
					if err != nil {
						return false, err
					}
				}
				task.ThreadID, task.FirstMessageID = threadID, firstID
				return false, save(func(t *Task) {
					t.ThreadID, t.FirstMessageID = threadID, firstID
					if created { // an adopted one may predate an edit
						e.markShown(t, &task, showTag, showPost, showTitle)
					}
				})
			}
			// Text mode: starter message, then a thread hanging off it.
			if task.StarterMessageID == "" {
				starterNonce := ActionNonce(task.ID, generation+":starter")
				id, found, err := client.MessageWithNonce(task.ChannelID, starterNonce)
				if err != nil {
					return false, err
				}
				if !found {
					if id, err = client.PostMessage(task.ChannelID, StarterMessage(&task), starterNonce); err != nil {
						return false, err
					}
				}
				task.StarterMessageID = id
				return false, save(func(t *Task) {
					t.StarterMessageID = id
					if !found { // a recovered one may predate an edit
						e.markShown(t, &task, showStarter)
					}
				})
			}
			// Adopt the message's existing thread when a crash already
			// created one (Discord allows one thread per message).
			if id, _, getErr := e.findDisplay(&task); getErr != nil {
				return false, getErr
			} else if id != "" {
				return false, save(func(t *Task) { t.ThreadID = id })
			}
			threadID, createErr := client.CreateThreadFromMessage(task.ChannelID, task.StarterMessageID, name)
			if createErr != nil {
				return false, createErr
			}
			return false, save(func(t *Task) {
				t.ThreadID = threadID
				e.markShown(t, &task, showTitle)
			})
		}
		// Thread exists; text mode still owes its first post inside it.
		firstNonce := ActionNonce(task.ID, generation+":first")
		if foundID, found, scanErr := client.MessageWithNonce(task.ThreadID, firstNonce); scanErr != nil {
			return false, scanErr
		} else if found {
			return false, save(func(t *Task) { t.FirstMessageID = foundID })
		}
		firstID, postErr := client.PostMessage(task.ThreadID, FirstPost(&task), firstNonce)
		if postErr != nil {
			return false, postErr
		}
		task.FirstMessageID = firstID
		return false, save(func(t *Task) {
			t.FirstMessageID = firstID
			e.markShown(t, &task, showPost)
		})
	}
	for range 8 {
		done, err := step()
		if IsNotFound(err) {
			err = rebuild(err)
		}
		if err != nil {
			release()
			return err
		}
		if done {
			return nil
		}
	}
	release()
	return errf("task %q display did not converge", taskID)
}

// displayComplete reports whether a task's Discord display is fully built:
// forum mode needs thread + first message (one API call makes both); text
// mode needs starter + thread + first post inside the thread.
func displayComplete(t *Task) bool {
	if t.ThreadID == "" {
		return false
	}
	return t.ChannelKind == ChannelKindForum || t.FirstMessageID != ""
}

// tagIDsFor resolves the task's state tag to forum tag ids ("" tag or
// missing id → no tags; text channels never reach here).
func (e *Env) tagIDsFor(t *Task) []string {
	tag := StateTag(t)
	if tag == "" {
		return nil
	}
	if id, ok := e.Channel.Tags[tag]; ok && id != "" {
		return []string{id}
	}
	return nil
}

// Tick runs one check pass over every open task: due reminders, thread
// repair, linked-job health, check-by deadlines. Healthy tasks post nothing.
// Claims serialize construction; recovery depends on visible Discord history.
func Tick(e *Env, jobs map[string]JobFacts) (*TickResult, error) {
	if err := validateEnv(e); err != nil {
		return nil, err
	}
	client := e.discord()
	end := client.clock().Add(tickLimit)
	client.Deadline = end
	defer func() { client.Deadline = time.Time{} }()
	result := &TickResult{}
	var open []Task
	first := 0
	if err := WithStore(e.Home, func(s *Store) (bool, error) {
		changed := false
		for _, t := range s.OpenTasks() {
			if t.OwnerID == "" && e.OwnerID != "" {
				t.OwnerID = e.OwnerID
				changed = true
			}
			open = append(open, *t)
		}
		first = max(0, slices.IndexFunc(open, func(t Task) bool { return t.ID == s.NextTask }))
		return changed, nil
	}); err != nil {
		return nil, err
	}
	// Do not clear display references or consume wakes against a deleted
	// parent. Only explicit reconciliation chooses a replacement.
	if len(open) > 0 {
		if _, err := client.GetChannel(e.Channel.ID); err != nil {
			return nil, errf("tasks channel unavailable: %v", err)
		}
	}
	for i := range open {
		task := open[(first+i)%len(open)]
		turn := client.clock().Add(taskLimit)
		short := turn.After(end)
		if short {
			turn = end
		}
		client.Deadline = turn
		e.tickTask(task, jobs, result)
		if client.clock().Before(turn) {
			continue
		}
		// Saved at once, so that even a killed tick moves on. A task that got
		// less than its full share goes first next time.
		next := task.ID
		if !short {
			next = open[(first+i+1)%len(open)].ID
		}
		if err := WithStore(e.Home, func(s *Store) (bool, error) {
			s.NextTask = next
			return true, nil
		}); err != nil {
			return nil, err
		}
		if waiting := len(open) - i - 1; waiting > 0 && !client.clock().Before(end) {
			result.Errors = append(result.Errors, fmt.Sprintf("out of time: %d tasks wait for the next check", waiting))
			break
		}
	}
	return result, nil
}

func (e *Env) tickTask(task Task, jobs map[string]JobFacts, result *TickResult) {
	if task.ClaimHeld("create", e.now()) {
		return
	}
	if task.PendingClose != "" {
		if _, err := closeTask(e, task.ID, task.CloseReason, task.PendingClose); err != nil && err != errCloseBusy {
			result.Errors = append(result.Errors, fmt.Sprintf("task %s: close: %v", task.ID, err))
		}
		return
	}
	e.checkThread(&task, result)
	if current := e.reloadTask(task.ID); current == nil || !displayComplete(current) {
		return
	}
	e.checkReminder(&task, result)
	e.checkJob(&task, jobs, result)
	e.checkWork(&task, result)
	e.checkByDeadline(&task, result)
	if task.needPending() {
		if current := e.reloadTask(task.ID); current != nil && current.needPending() {
			if err := e.deliverNeed(current); err != nil {
				result.Errors = append(result.Errors, err.Error())
			}
		}
	}
	if err := e.syncDisplay(task.ID); err != nil {
		result.Errors = append(result.Errors, fmt.Sprintf("task %s: display: %v", task.ID, err))
	}
}

// reloadTask re-reads the task so each check sees the freshest record (an
// earlier check this tick may have changed it).
func (e *Env) reloadTask(taskID string) *Task {
	var out *Task
	_ = WithStore(e.Home, func(s *Store) (bool, error) {
		if t := s.FindByID(taskID); t != nil && t.Open() && t.PendingClose == "" {
			copy := *t
			out = &copy
		}
		return false, nil
	})
	return out
}

// checkThread resumes crashed creations, reopens user-archived threads (a
// user closing a thread is not "done"), and recreates deleted ones.
func (e *Env) checkThread(task *Task, result *TickResult) {
	current := e.reloadTask(task.ID)
	if current == nil {
		return
	}
	client := e.discord()
	if current.ChannelID != e.Channel.ID || current.ChannelKind != e.Channel.Kind {
		e.replaceDisplay(current, result)
		return
	}
	if current.State == StateCreating || !displayComplete(current) {
		if err := ensureDisplay(e, current.ID, "create"); err != nil {
			if err == errDisplayBusy {
				return
			}
			result.Errors = append(result.Errors,
				fmt.Sprintf("task %s: thread create resume: %v", current.ID, err))
			return
		}
		resumed := e.reloadTask(current.ID)
		if resumed == nil {
			return
		}
		if resumed.State == StateCreating {
			_ = WithStore(e.Home, func(s *Store) (bool, error) {
				if t := s.FindByID(current.ID); t != nil && t.State == StateCreating {
					t.State = StateOpen
					t.syncOpenState()
					t.UpdatedAt = e.now().UTC().Format(time.RFC3339)
					return true, nil
				}
				return false, nil
			})
		}
		result.Actions = append(result.Actions, fmt.Sprintf("task %s: thread created", current.ID))
		current = resumed // a thread found again may be archived
	}
	thread, err := client.GetChannel(current.ThreadID)
	if err == nil && thread != nil && !thread.Archived {
		return // healthy: nothing to post
	}
	if err == nil && thread != nil && thread.Archived {
		acquired := false
		if err := WithStore(e.Home, func(s *Store) (bool, error) {
			t := s.FindByID(current.ID)
			if t == nil || !t.Open() || t.PendingClose != "" || t.ThreadID != current.ThreadID {
				return false, nil
			}
			_, acquired = t.AcquireClaim("reopen", e.now())
			return acquired, nil
		}); err != nil {
			result.Errors = append(result.Errors, err.Error())
			return
		}
		if acquired {
			defer e.releaseClaim(current.ID, "reopen")
			if err := client.ArchiveThread(current.ThreadID, false); err != nil && !IsNotFound(err) {
				result.Errors = append(result.Errors,
					fmt.Sprintf("task %s: reopen: %v", current.ID, err))
				return
			}
			result.Actions = append(result.Actions, fmt.Sprintf("task %s: reopened thread", current.ID))
		}
		return
	}
	if !IsNotFound(err) {
		result.Errors = append(result.Errors, fmt.Sprintf("task %s: thread check: %v", current.ID, err))
		return
	}
	e.replaceDisplay(current, result)
}

// Serialize deletion repair and migration under the same claim. Recheck
// both IDs so a stale 404 cannot clear a concurrent replacement.
func (e *Env) replaceDisplay(current *Task, result *TickResult) {
	acquired := false
	if err := WithStore(e.Home, func(s *Store) (bool, error) {
		t := s.FindByID(current.ID)
		if t == nil || !t.Open() || t.PendingClose != "" || t.ThreadID != current.ThreadID || t.ChannelID != current.ChannelID {
			return false, nil
		}
		if _, ok := t.AcquireClaim("create", e.now()); !ok {
			return false, nil
		}
		acquired = true
		t.resetDisplay(e.Channel)
		return true, nil
	}); err != nil {
		result.Errors = append(result.Errors, err.Error())
		return
	}
	if !acquired {
		return
	}
	if err := ensureDisplay(e, current.ID, "create", true); err != nil {
		result.Errors = append(result.Errors,
			fmt.Sprintf("task %s: recreate thread: %v", current.ID, err))
		return
	}
	if recreated := e.reloadTask(current.ID); recreated != nil {
		result.Actions = append(result.Actions, fmt.Sprintf("task %s: recreated thread", current.ID))
	}
}

// repairOf is the display key of what replaced a thread or starter message.
func repairOf(replaced string) string { return "repair:" + replaced }

func (t *Task) resetDisplay(channel ChannelMeta) {
	if replaced := cmp.Or(t.ThreadID, t.StarterMessageID); replaced != "" {
		t.DisplayKey = repairOf(replaced)
	}
	t.ChannelID, t.ChannelKind = channel.ID, channel.Kind
	t.ThreadID, t.StarterMessageID, t.FirstMessageID, t.Shown = "", "", "", nil
	t.NoOrphan = true // nothing created under this key yet
}

// checkReminder posts a due reminder straight from the record — no cron job,
// no model call. Claim + nonce make it exactly-once per due instance.
func (e *Env) checkReminder(task *Task, result *TickResult) {
	current := e.reloadTask(task.ID)
	if current == nil || current.ThreadID == "" {
		return
	}
	now := e.now()
	due, instance, late := ReminderDue(current, now)
	if !due {
		return
	}
	instanceKey := slotKey(instance)
	claimKey := current.wakeClaim(claimKey("reminder", instanceKey))
	body := e.guided(current, ReminderMessage(current, instanceKey, late), current.reminder(), 1)
	status, err := e.postOnce(current, claimKey, body, func(t *Task) bool {
		slot, owed := t.owedSlot(now)
		return t.WakeSequence == current.WakeSequence && owed && slotKey(slot) == instanceKey
	})
	if err != nil {
		result.Errors = append(result.Errors, fmt.Sprintf("task %s: reminder %v", current.ID, err))
	}
	if status == skipped {
		return
	}
	e.finalizeReminder(current.ID, claimKey, instanceKey, current.WakeSequence)
	if status == recovered {
		result.Actions = append(result.Actions,
			fmt.Sprintf("task %s: reminder already posted (recovered claim)", current.ID))
	} else if late {
		result.Actions = append(result.Actions, fmt.Sprintf("task %s: reminder posted (late)", current.ID))
	} else {
		result.Actions = append(result.Actions, fmt.Sprintf("task %s: reminder posted", current.ID))
	}
}

func (e *Env) finalizeReminder(taskID, claim, instanceKey string, sequence uint64) {
	_ = WithStore(e.Home, func(s *Store) (bool, error) {
		t := s.FindByID(taskID)
		if t == nil {
			return false, nil
		}
		t.ReleaseClaim(claim)
		if t.WakeSequence != sequence {
			return true, nil
		}
		t.LastPostedFor, t.ReminderAnswered = max(t.LastPostedFor, instanceKey), false
		if t.OwedSlot <= instanceKey {
			t.OwedSlot = ""
		}
		t.UpdatedAt = e.now().UTC().Format(time.RFC3339)
		return true, nil
	})
}

// releaseClaim drops the claim of a FAILED Discord action so the next tick
// retries immediately with the same nonce. Past Discord's dedup window,
// recovery depends on the bot-authored marker remaining in recent history.
func (e *Env) releaseClaim(taskID string, keys ...string) {
	if len(keys) == 0 {
		return
	}
	_ = WithStore(e.Home, func(s *Store) (bool, error) {
		t := s.FindByID(taskID)
		if t == nil {
			return false, nil
		}
		for _, key := range keys {
			t.ReleaseClaim(key)
		}
		return true, nil
	})
}

// getsDeliveries reports whether the task's cron job is to deliver to it.
func (e *Env) getsDeliveries(task *Task) (gets bool) {
	_ = WithStore(e.Home, func(s *Store) (bool, error) {
		to := s.deliveryTask(task.Wake.JobID)
		gets = to != nil && to.ID == task.ID
		return false, nil
	})
	return gets
}

// checkJob compares the linked cron job with the task. A fault marks the
// task Broken and pings once per distinct fault; recovery clears Broken
// quietly. A healthy or retrying job posts nothing.
func (e *Env) checkJob(task *Task, jobs map[string]JobFacts, result *TickResult) {
	current := e.reloadTask(task.ID)
	if current == nil || current.ThreadID == "" {
		return
	}
	if current.Wake.Kind != WakeJob && current.Wake.Kind != WakeExistingJob {
		return
	}
	if current.Wake.SetupKey != "" {
		return
	} // setup errors are surfaced by the cron executor
	facts, checked := jobs[current.Wake.JobID]
	var held []Fault
	if current.Wake.JobID == "" {
		// Creation must persist the task and obtain a thread before cron
		// can target it. A crash in that window cannot hide forever.
		const linkGrace = 15 * time.Minute
		if created, err := ParseTime(current.CreatedAt); err == nil && e.now().Sub(created) < linkGrace {
			return
		}
		held = []Fault{faultOf(FaultJobUnlinked, "")}
	} else if !checked {
		return // linked after the bridge listed tasks, not confirmed missing
	} else {
		// Reconcile from facts every pass, including after a crash between
		// recording a replacement thread and updating the cron store.
		if facts.Exists && facts.Delivery != current.address() && displayComplete(current) && e.getsDeliveries(current) {
			result.Retarget = append(result.Retarget, *e.jobTarget(current, facts.Delivery))
		}
		judged := facts
		if current.lateChecks(facts, e.now()) >= overdueChecks {
			judged.SchedulerRanAt = nil // it had its chance
		}
		held = JobFaults(judged, e.now())
	}
	if err := e.observeFaults(current, held, facts, result); err != nil {
		result.Errors = append(result.Errors, fmt.Sprintf("task %s: fault %v", current.ID, err))
	}
}

// checkByDeadline pings once when a task's check-by time passes, or when late
// work seems to have stalled.
func (e *Env) checkByDeadline(task *Task, result *TickResult) {
	current := e.reloadTask(task.ID)
	if current == nil || current.ThreadID == "" || !CheckByDue(current, e.now()) {
		return
	}
	body, ask, action := NeedsYouMessage(current), current.checkpoint(shownTime), "needs you (check-by passed)"
	if current.Type == TypeWorking {
		body, ask, action = StalledMessage(current), current.stalled(shownTime), "may have stalled"
	}
	body = e.guided(current, body, ask, 1)
	claim := current.wakeClaim("checkby")
	status, err := e.postOnce(current, claim, body, func(t *Task) bool {
		return t.WakeSequence == current.WakeSequence && CheckByDue(t, e.now())
	})
	if err != nil {
		result.Errors = append(result.Errors, fmt.Sprintf("task %s: checkpoint %v", current.ID, err))
	}
	if status == skipped {
		return
	}
	e.finalizeCheckBy(current, claim)
	if status == posted {
		result.Actions = append(result.Actions, fmt.Sprintf("task %s: %s", current.ID, action))
	}
}

// finalizeCheckBy records the ping about the task as it was when posted.
func (e *Env) finalizeCheckBy(pinged *Task, claim string) {
	_ = WithStore(e.Home, func(s *Store) (bool, error) {
		t := s.FindByID(pinged.ID)
		if t == nil || !t.Open() || t.WakeSequence != pinged.WakeSequence || t.CheckByPinged {
			return false, nil
		}
		t.CheckByPinged = true
		t.StallOver = t.ReportedAt != pinged.ReportedAt // an update came in meanwhile
		t.syncOpenState()
		t.UpdatedAt = e.now().UTC().Format(time.RFC3339)
		t.ReleaseClaim(claim)
		return true, nil
	})
}
