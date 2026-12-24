package hometasks

import (
	"fmt"
	"time"
)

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
	step := func() (done bool, err error) {
		var task Task
		err = WithStore(e.Home, func(s *Store) (bool, error) {
			t := s.FindByID(taskID)
			if t == nil {
				return false, errf("task %q not found", taskID)
			}
			if displayComplete(t) {
				task = *t
				return false, nil
			}
			if !held {
				_, ok := t.AcquireClaim(claimKey, e.now())
				if !ok {
					return false, errf("task %q display is being built by another process", taskID)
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
				threadID, firstID, err := client.FindActiveThread(e.GuildID, task.ChannelID, name, task.ID)
				if err == nil && threadID == "" {
					threadID, firstID, err = client.CreateForumThread(task.ChannelID, name, FirstPost(&task), e.tagIDsFor(&task))
				}
				if err != nil {
					return false, err
				}
				return false, WithStore(e.Home, func(s *Store) (bool, error) {
					t := s.FindByID(taskID)
					if t == nil {
						return false, errf("task %q not found", taskID)
					}
					t.ThreadID = threadID
					t.FirstMessageID = firstID
					t.UpdatedAt = e.now().UTC().Format(time.RFC3339)
					return true, nil
				})
			}
			// Text mode: starter message, then a thread hanging off it.
			if task.StarterMessageID == "" {
				starterNonce := ActionNonce(task.ID, generation+":starter")
				if id, found, scanErr := client.MessageWithNonce(task.ChannelID, starterNonce); scanErr != nil {
					return false, scanErr
				} else if found {
					task.StarterMessageID = id
				} else {
					id, postErr := client.PostMessage(task.ChannelID, StarterMessage(&task), starterNonce)
					if postErr != nil {
						return false, postErr
					}
					task.StarterMessageID = id
				}
				return false, WithStore(e.Home, func(s *Store) (bool, error) {
					t := s.FindByID(taskID)
					if t == nil {
						return false, errf("task %q not found", taskID)
					}
					t.StarterMessageID = task.StarterMessageID
					t.UpdatedAt = e.now().UTC().Format(time.RFC3339)
					return true, nil
				})
			}
			// Adopt the message's existing thread when a crash already
			// created one (Discord allows one thread per message).
			if msg, getErr := client.GetMessage(task.ChannelID, task.StarterMessageID); getErr != nil {
				return false, getErr
			} else if msg.Thread != nil {
				return false, setThreadID(e, taskID, msg.Thread.ID)
			}
			threadID, createErr := client.CreateThreadFromMessage(task.ChannelID, task.StarterMessageID, name)
			if createErr != nil {
				return false, createErr
			}
			return false, setThreadID(e, taskID, threadID)
		}
		// Thread exists; text mode still owes its first post inside it.
		firstNonce := ActionNonce(task.ID, generation+":first")
		if foundID, found, scanErr := client.MessageWithNonce(task.ThreadID, firstNonce); scanErr != nil {
			return false, scanErr
		} else if found {
			return false, WithStore(e.Home, func(s *Store) (bool, error) {
				t := s.FindByID(taskID)
				if t == nil {
					return false, errf("task %q not found", taskID)
				}
				t.FirstMessageID = foundID
				t.UpdatedAt = e.now().UTC().Format(time.RFC3339)
				return true, nil
			})
		}
		firstID, postErr := client.PostMessage(task.ThreadID, FirstPost(&task), firstNonce)
		if postErr != nil {
			return false, postErr
		}
		return false, WithStore(e.Home, func(s *Store) (bool, error) {
			t := s.FindByID(taskID)
			if t == nil {
				return false, errf("task %q not found", taskID)
			}
			t.FirstMessageID = firstID
			t.UpdatedAt = e.now().UTC().Format(time.RFC3339)
			return true, nil
		})
	}
	for range 8 {
		done, err := step()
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

func setThreadID(e *Env, taskID, threadID string) error {
	return WithStore(e.Home, func(s *Store) (bool, error) {
		t := s.FindByID(taskID)
		if t == nil {
			return false, errf("task %q not found", taskID)
		}
		t.ThreadID = threadID
		t.UpdatedAt = e.now().UTC().Format(time.RFC3339)
		return true, nil
	})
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
	result := &TickResult{}
	var open []Task
	if err := WithStore(e.Home, func(s *Store) (bool, error) {
		for _, t := range s.OpenTasks() {
			open = append(open, *t)
		}
		return false, nil
	}); err != nil {
		return nil, err
	}
	// Do not clear display references or consume wakes against a deleted
	// parent. Only explicit reconciliation chooses a replacement.
	if len(open) > 0 {
		if _, err := e.discord().GetChannel(e.Channel.ID); err != nil {
			return nil, errf("tasks channel unavailable: %v", err)
		}
	}
	for _, snapshot := range open {
		task := snapshot
		e.checkThread(&task, result)
		e.checkReminder(&task, result)
		e.checkJob(&task, jobs, result)
		e.checkByDeadline(&task, result)
	}
	return result, nil
}

// reloadTask re-reads the task so each check sees the freshest record (an
// earlier check this tick may have changed it).
func (e *Env) reloadTask(taskID string) *Task {
	var out *Task
	_ = WithStore(e.Home, func(s *Store) (bool, error) {
		if t := s.FindByID(taskID); t != nil && t.Open() {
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
			result.Errors = append(result.Errors,
				fmt.Sprintf("task %s: thread create resume: %v", current.ID, err))
			return
		}
		if resumed := e.reloadTask(current.ID); resumed != nil {
			if resumed.State == StateCreating {
				_ = WithStore(e.Home, func(s *Store) (bool, error) {
					if t := s.FindByID(current.ID); t != nil && t.State == StateCreating {
						t.State = StateOpen
						t.UpdatedAt = e.now().UTC().Format(time.RFC3339)
						return true, nil
					}
					return false, nil
				})
				resumed.State = StateOpen
			}
			result.Actions = append(result.Actions, fmt.Sprintf("task %s: thread created", current.ID))
			result.NewThreads = append(result.NewThreads, NewThread{
				TaskID: resumed.ID, ThreadID: resumed.ThreadID,
				ThreadName: ThreadName(resumed), OpeningText: FirstPost(resumed),
			})
		}
		return
	}
	thread, err := client.GetChannel(current.ThreadID)
	if err == nil && thread != nil && !thread.Archived {
		return // healthy: nothing to post
	}
	if err == nil && thread != nil && thread.Archived {
		if !current.ClaimHeld("reopen", e.now()) {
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
		if t == nil || !t.Open() || t.ThreadID != current.ThreadID || t.ChannelID != current.ChannelID {
			return false, nil
		}
		if _, ok := t.AcquireClaim("create", e.now()); !ok {
			return false, nil
		}
		acquired = true
		t.DisplayKey = "repair:" + current.ThreadID
		t.ChannelID, t.ChannelKind = e.Channel.ID, e.Channel.Kind
		t.ThreadID = ""
		t.StarterMessageID = ""
		t.FirstMessageID = ""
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
		result.NewThreads = append(result.NewThreads, NewThread{
			TaskID: recreated.ID, ThreadID: recreated.ThreadID,
			ThreadName: ThreadName(recreated), OpeningText: FirstPost(recreated),
		})
	}
}

// checkReminder posts a due reminder straight from the record — no cron job,
// no model call. Claim + nonce make it exactly-once per due instance.
func (e *Env) checkReminder(task *Task, result *TickResult) {
	current := e.reloadTask(task.ID)
	if current == nil || current.ThreadID == "" {
		return
	}
	due, instance, late := ReminderDue(current, e.now())
	if !due {
		return
	}
	instanceKey := instance.UTC().Format(time.RFC3339)
	claimKey := claimKey("reminder", instanceKey)
	client := e.discord()
	nonce := ActionNonce(current.ID, claimKey)
	// Self-heal BEFORE claiming: if a previous attempt's post landed (crash
	// after send, past Discord's dedup window), just record the watermark.
	// This runs claim-free so a still-fresh claim can never block the heal.
	if _, found, err := client.MessageWithNonce(current.ThreadID, nonce); err != nil {
		result.Errors = append(result.Errors, fmt.Sprintf("task %s: reminder history: %v", current.ID, err))
		return
	} else if found {
		e.finalizeReminder(current.ID, claimKey, instanceKey)
		result.Actions = append(result.Actions,
			fmt.Sprintf("task %s: reminder already posted (recovered claim)", current.ID))
		return
	}
	claimed := false
	_ = WithStore(e.Home, func(s *Store) (bool, error) {
		t := s.FindByID(current.ID)
		if t == nil || !t.Open() {
			return false, nil
		}
		// Re-check the watermark under lock: another process may have posted.
		if t.LastPostedFor >= instanceKey {
			return false, nil
		}
		if _, ok := t.AcquireClaim(claimKey, e.now()); !ok {
			return false, nil
		}
		claimed = true
		return true, nil
	})
	if !claimed {
		return
	}
	if _, err := client.PostMessage(current.ThreadID, ReminderMessage(current, instanceKey, late), nonce); err != nil {
		result.Errors = append(result.Errors, fmt.Sprintf("task %s: reminder post: %v", current.ID, err))
		e.releaseClaim(current.ID, claimKey)
		return
	}
	e.finalizeReminder(current.ID, claimKey, instanceKey)
	if late {
		result.Actions = append(result.Actions, fmt.Sprintf("task %s: reminder posted (late)", current.ID))
	} else {
		result.Actions = append(result.Actions, fmt.Sprintf("task %s: reminder posted", current.ID))
	}
}

func (e *Env) finalizeReminder(taskID, claim, instanceKey string) {
	_ = WithStore(e.Home, func(s *Store) (bool, error) {
		t := s.FindByID(taskID)
		if t == nil {
			return false, nil
		}
		if t.LastPostedFor < instanceKey {
			t.LastPostedFor = instanceKey
		}
		t.UpdatedAt = e.now().UTC().Format(time.RFC3339)
		t.ReleaseClaim(claim)
		return true, nil
	})
}

// releaseClaim drops the claim of a FAILED Discord action so the next tick
// retries immediately with the same nonce. Past Discord's dedup window,
// recovery depends on that nonce still being visible in recent history.
func (e *Env) releaseClaim(taskID, key string) {
	_ = WithStore(e.Home, func(s *Store) (bool, error) {
		if t := s.FindByID(taskID); t != nil {
			t.ReleaseClaim(key)
			return true, nil
		}
		return false, nil
	})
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
	facts, checked := jobs[current.Wake.JobID]
	var key, cause string
	if current.Wake.JobID == "" {
		// Creation must persist the task and obtain a thread before cron
		// can target it. A crash in that window cannot hide forever.
		const linkGrace = 15 * time.Minute
		if created, err := ParseTime(current.CreatedAt); err == nil && e.now().Sub(created) < linkGrace {
			return
		}
		key, cause = FaultJobUnlinked, "its cron job was never linked; recreate the watcher"
	} else if !checked {
		return // linked after the bridge listed tasks, not confirmed missing
	} else {
		// Reconcile from facts every pass, including after a crash between
		// recording a replacement thread and updating the cron store.
		if current.Wake.JobOwned && facts.Exists && displayComplete(current) {
			target := "discord:" + current.ChannelID + ":" + current.ThreadID
			if facts.Delivery != target {
				result.Retarget = append(result.Retarget, JobTarget{JobID: current.Wake.JobID, Previous: facts.Delivery, Delivery: target, URL: ThreadURL(e.GuildID, current.ThreadID)})
			}
		}
		key, cause = JobFault(facts, e.now())
	}
	if key == "" {
		if current.FaultKey != "" {
			// Recovery: quiet — clear the fault and return to open.
			_ = WithStore(e.Home, func(s *Store) (bool, error) {
				t := s.FindByID(current.ID)
				if t == nil || !t.Open() || t.FaultSequence != current.FaultSequence {
					return false, nil
				}
				t.FaultKey = ""
				t.FaultPinged = false
				if t.State == StateBroken {
					t.State = StateOpen
					e.refreshStateDisplay(t)
				}
				t.UpdatedAt = e.now().UTC().Format(time.RFC3339)
				return true, nil
			})
			result.Actions = append(result.Actions, fmt.Sprintf("task %s: recovered", current.ID))
		}
		return
	}
	if current.FaultKey == key && current.FaultPinged {
		return // same fault already reported; no repeat until it recovered
	}
	claimKeyFor := claimKey("fault", key)
	if current.FaultSequence != 0 {
		claimKeyFor = claimKey(claimKeyFor, fmt.Sprint(current.FaultSequence))
	}
	client := e.discord()
	nonce := ActionNonce(current.ID, claimKeyFor)
	// Scan before claiming so a still-fresh claim can't block the heal.
	if _, found, err := client.MessageWithNonce(current.ThreadID, nonce); err != nil {
		result.Errors = append(result.Errors, fmt.Sprintf("task %s: fault history: %v", current.ID, err))
		return
	} else if found {
		e.finalizeFault(current.ID, claimKeyFor, key, current.FaultSequence)
		result.Actions = append(result.Actions,
			fmt.Sprintf("task %s: fault %s already reported (recovered claim)", current.ID, key))
		return
	}
	claimed := false
	_ = WithStore(e.Home, func(s *Store) (bool, error) {
		t := s.FindByID(current.ID)
		if t == nil || !t.Open() || t.FaultSequence != current.FaultSequence || t.Wake.JobID != current.Wake.JobID {
			return false, nil
		}
		if t.FaultKey == key && t.FaultPinged {
			return false, nil
		}
		if _, ok := t.AcquireClaim(claimKeyFor, e.now()); !ok {
			return false, nil
		}
		claimed = true
		return true, nil
	})
	if !claimed {
		return
	}
	if current.ThreadID != "" {
		if _, err := client.PostMessage(current.ThreadID, FaultMessage(current, cause), nonce); err != nil {
			result.Errors = append(result.Errors, fmt.Sprintf("task %s: fault post: %v", current.ID, err))
			e.releaseClaim(current.ID, claimKeyFor)
			return
		}
	}
	e.finalizeFault(current.ID, claimKeyFor, key, current.FaultSequence)
	result.Actions = append(result.Actions, fmt.Sprintf("task %s: broken (%s)", current.ID, key))
}

func (e *Env) finalizeFault(taskID, claim, key string, sequence uint64) {
	_ = WithStore(e.Home, func(s *Store) (bool, error) {
		t := s.FindByID(taskID)
		if t == nil || !t.Open() || t.FaultSequence != sequence {
			return false, nil
		}
		t.FaultKey = key
		t.FaultPinged = true
		t.FaultSequence++
		t.State = StateBroken
		t.UpdatedAt = e.now().UTC().Format(time.RFC3339)
		t.ReleaseClaim(claim)
		e.refreshStateDisplay(t)
		return true, nil
	})
}

// checkByDeadline marks a task Needs you once its check-by time passes.
func (e *Env) checkByDeadline(task *Task, result *TickResult) {
	current := e.reloadTask(task.ID)
	if current == nil || current.ThreadID == "" || !CheckByDue(current, e.now()) {
		return
	}
	claim := "checkby"
	client := e.discord()
	nonce := ActionNonce(current.ID, claim)
	// Scan before claiming so a still-fresh claim can't block the heal.
	if _, found, err := client.MessageWithNonce(current.ThreadID, nonce); err != nil {
		result.Errors = append(result.Errors, fmt.Sprintf("task %s: checkpoint history: %v", current.ID, err))
		return
	} else if found {
		e.finalizeCheckBy(current.ID, claim)
		return
	}
	claimed := false
	_ = WithStore(e.Home, func(s *Store) (bool, error) {
		t := s.FindByID(current.ID)
		if t == nil || t.CheckByPinged || !t.Open() {
			return false, nil
		}
		if _, ok := t.AcquireClaim(claim, e.now()); !ok {
			return false, nil
		}
		claimed = true
		return true, nil
	})
	if !claimed {
		return
	}
	if current.ThreadID != "" {
		if _, err := client.PostMessage(current.ThreadID, NeedsYouMessage(current), nonce); err != nil {
			result.Errors = append(result.Errors, fmt.Sprintf("task %s: needs-you post: %v", current.ID, err))
			e.releaseClaim(current.ID, claim)
			return
		}
	}
	e.finalizeCheckBy(current.ID, claim)
	result.Actions = append(result.Actions, fmt.Sprintf("task %s: needs you (check-by passed)", current.ID))
}

func (e *Env) finalizeCheckBy(taskID, claim string) {
	_ = WithStore(e.Home, func(s *Store) (bool, error) {
		t := s.FindByID(taskID)
		if t == nil || !t.Open() {
			return false, nil
		}
		t.CheckByPinged = true
		t.State = StateNeedsYou
		t.UpdatedAt = e.now().UTC().Format(time.RFC3339)
		t.ReleaseClaim(claim)
		e.refreshStateDisplay(t)
		return true, nil
	})
}

// refreshStateDisplay shows the new state on the thread: forum threads get
// the state tag, text-mode threads get their starter message edited. Thread
// renames are NOT done here — Discord rate-limits them strictly.
// Best-effort: display drift heals on the next transition; the store is truth.
func (e *Env) refreshStateDisplay(t *Task) {
	client := e.discord()
	if t.ChannelKind == ChannelKindForum && t.ThreadID != "" {
		if ids := e.tagIDsFor(t); len(ids) > 0 {
			_ = client.SetAppliedTags(t.ThreadID, ids)
		}
		return
	}
	if t.StarterMessageID != "" {
		_ = client.EditMessage(t.ChannelID, t.StarterMessageID, StarterMessage(t))
	}
}
