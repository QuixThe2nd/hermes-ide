package hometasks

import (
	"testing"
	"time"
)

var testNow = time.Date(2026, 12, 24, 12, 0, 0, 0, time.UTC)

func future(hours int) string {
	return testNow.Add(time.Duration(hours) * time.Hour).Format(time.RFC3339)
}

func past(hours int) string {
	return testNow.Add(-time.Duration(hours) * time.Hour).Format(time.RFC3339)
}

func healthyJob() JobFacts {
	return JobFacts{Exists: true, Enabled: true, State: "scheduled",
		Kind: "interval", NextRunAt: future(1)}
}

// JobFault is the cause a display names first.
func JobFault(j JobFacts, now time.Time) (key, cause string) {
	if held := JobFaults(j, now); len(held) > 0 {
		return held[0].Key, held[0].Cause
	}
	return "", ""
}

func TestJobFaultTable(t *testing.T) {
	cases := []struct {
		name string
		job  JobFacts
		want string
	}{
		{"healthy", healthyJob(), ""},
		{"gone entirely", JobFacts{Exists: false}, FaultJobMissing},
		{"gone after success", JobFacts{LatestExecutionStatus: "ok"}, FaultJobMissing},
		{"gone, last run failed", JobFacts{Exists: false,
			LatestExecutionStatus: "error", LatestExecutionError: "boom"}, FaultJobMissing},
		{"gone, claimed", JobFacts{LatestExecutionStatus: "claimed"}, ""},
		{"gone, running", JobFacts{LatestExecutionStatus: "running"}, ""},
		{"gone, unknown", JobFacts{LatestExecutionStatus: "unknown"}, FaultJobMissing},
		{"failed execution", func() JobFacts { j := healthyJob(); j.LatestExecutionStatus = "failed"; return j }(), FaultJobFailing},
		{"unknown execution", func() JobFacts { j := healthyJob(); j.LatestExecutionStatus = "unknown"; return j }(), FaultJobInterrupt},
		{"ordinary recurrence is not a retry", func() JobFacts {
			j := healthyJob()
			j.LastStatus, j.FailureStreak = "error", 3
			return j
		}(), FaultJobFailing},
		{"gone, completed run", JobFacts{LatestExecutionStatus: "completed"}, FaultJobMissing},
		{"gone, failed", JobFacts{LatestExecutionStatus: "failed", LatestExecutionError: "boom"}, FaultJobMissing},
		{"interrupted", func() JobFacts { j := healthyJob(); j.Interrupted = true; return j }(),
			FaultJobInterrupt},
		{"paused", func() JobFacts { j := healthyJob(); j.Paused = true; return j }(),
			FaultJobPaused},
		{"state paused", func() JobFacts { j := healthyJob(); j.State = "paused"; return j }(),
			FaultJobPaused},
		{"disabled", func() JobFacts { j := healthyJob(); j.Enabled = false; return j }(),
			FaultJobDisabled},
		{"completed", func() JobFacts { j := healthyJob(); j.State = "completed"; return j }(),
			FaultJobCompleted},
		{"delivery failed", func() JobFacts {
			j := healthyJob()
			j.LastDeliveryError = "403 forbidden"
			return j
		}(), FaultJobDelivery},
		{"error state, no future run", func() JobFacts {
			j := healthyJob()
			j.State, j.NextRunAt, j.LastError = "error", "", "provider down"
			return j
		}(), FaultJobError},
		{"error state with future retry is healthy", func() JobFacts {
			j := healthyJob()
			j.State = "error" // future NextRunAt already set by healthyJob
			j.SchedulerRetry = true
			return j
		}(), ""},
		{"failing with future retry is healthy", func() JobFacts {
			j := healthyJob()
			j.LastStatus, j.FailureStreak = "error", 3
			j.SchedulerRetry = true
			return j
		}(), ""},
		{"failing without retry", func() JobFacts {
			j := healthyJob()
			j.LastStatus, j.FailureStreak, j.NextRunAt, j.LastError = "error", 3, "", "boom"
			return j
		}(), FaultJobFailing},
		{"overdue beyond grace", func() JobFacts {
			j := healthyJob()
			j.NextRunAt = testNow.Add(-(OverdueGraceSeconds + 60) * time.Second).Format(time.RFC3339)
			return j
		}(), FaultJobOverdue},
		{"overdue inside grace is healthy", func() JobFacts {
			j := healthyJob()
			j.NextRunAt = testNow.Add(-(OverdueGraceSeconds - 60) * time.Second).Format(time.RFC3339)
			return j
		}(), ""},
		{"overdue but claim live is healthy", func() JobFacts {
			j := healthyJob()
			j.NextRunAt = testNow.Add(-(OverdueGraceSeconds + 60) * time.Second).Format(time.RFC3339)
			j.RunClaimLive = true
			return j
		}(), ""},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			key, cause := JobFault(tc.job, testNow)
			if key != tc.want {
				t.Fatalf("want fault %q, got %q (%s)", tc.want, key, cause)
			}
			if (key == "") != (cause == "") {
				t.Fatalf("key/cause must agree: %q / %q", key, cause)
			}
		})
	}
}

func reminderTask(dueAt string, repeatSeconds int64) *Task {
	return &Task{ID: "t1", State: StateOpen, Type: TypeReminder,
		Wake: Wake{Kind: WakeDue, DueAt: dueAt, RepeatEverySeconds: repeatSeconds}}
}

func TestReminderDueOneShot(t *testing.T) {
	task := reminderTask(past(1), 0)
	due, instance, late := ReminderDue(task, testNow)
	if !due {
		t.Fatal("past one-shot reminder must be due")
	}
	if !late {
		t.Fatal("an hour past due is late")
	}
	if instance.Format(time.RFC3339) != past(1) {
		t.Fatalf("instance must be the due time, got %s", instance)
	}
	// Watermark set → exactly-once: never due again.
	task.LastPostedFor = past(1)
	if due, _, _ := ReminderDue(task, testNow); due {
		t.Fatal("watermarked one-shot must not be due again")
	}
}

func TestReminderNotYetDue(t *testing.T) {
	if due, _, _ := ReminderDue(reminderTask(future(1), 0), testNow); due {
		t.Fatal("future reminder is not due")
	}
}

func TestReminderLateWindow(t *testing.T) {
	recent := testNow.Add(-LateAfterSeconds * time.Second / 2).Format(time.RFC3339)
	if _, _, late := ReminderDue(reminderTask(recent, 0), testNow); late {
		t.Fatal("inside the late window is not late")
	}
}

func TestReminderRepeatSteps(t *testing.T) {
	base := testNow.Add(-3 * time.Hour)
	task := reminderTask(base.Format(time.RFC3339), 3600)
	due, instance, _ := ReminderDue(task, testNow)
	// Every instance up to now is owed; only the LATEST one posts — after
	// downtime the user gets one (late) reminder, not one per hour missed.
	if !due || !instance.Equal(testNow) {
		t.Fatalf("with 3 missed instances the latest must be owed, got due=%v instance=%s", due, instance)
	}
	// Watermark one step back: the instance right after it is owed.
	task.LastPostedFor = base.Add(2 * time.Hour).Format(time.RFC3339)
	due, instance, _ = ReminderDue(task, testNow)
	if !due || !instance.Equal(testNow) {
		t.Fatalf("the instance after the watermark must be owed, got due=%v instance=%s", due, instance)
	}
	// Watermark at the latest due instance (testNow itself) → nothing owed.
	task.LastPostedFor = testNow.Format(time.RFC3339)
	if due, _, _ := ReminderDue(task, testNow); due {
		t.Fatal("watermark at the latest instance means nothing owed")
	}
}

func TestReminderDueRepeatingFastForwardsMissedInstances(t *testing.T) {
	// 5h30m of downtime on an hourly repeat: the wake is due once, for the
	// most recent missed instance — never once per missed instance.
	anchor := testNow.Add(-5*time.Hour - 30*time.Minute)
	task := reminderTask(anchor.Format(time.RFC3339), 3600)
	due, instance, late := ReminderDue(task, testNow)
	if !due {
		t.Fatal("repeating reminder with missed instances must be due")
	}
	wantInstance := anchor.Add(5 * time.Hour) // 30 minutes ago
	if !instance.Equal(wantInstance) {
		t.Fatalf("expected the latest missed instance %s, got %s", wantInstance, instance)
	}
	if !late {
		t.Fatal("an instance missed by 30 minutes must be marked late")
	}
	// After posting that instance, the same window must not be due again:
	// the next instance is in the future.
	task.LastPostedFor = instance.Format(time.RFC3339)
	if dueAgain, _, _ := ReminderDue(task, testNow); dueAgain {
		t.Fatal("posting the latest missed instance must settle the repeat")
	}
}

func TestReminderSkippedStates(t *testing.T) {
	task := reminderTask(past(1), 0)
	task.State = StateCreating
	if due, _, _ := ReminderDue(task, testNow); due {
		t.Fatal("creating tasks never post reminders")
	}
	task.State = StateDone
	if due, _, _ := ReminderDue(task, testNow); due {
		t.Fatal("closed tasks never post reminders")
	}
}

func TestCheckByDue(t *testing.T) {
	task := &Task{ID: "t1", State: StateOpen, Wake: Wake{Kind: WakeCheckBy, CheckBy: past(1)}}
	if !CheckByDue(task, testNow) {
		t.Fatal("past check-by must be due")
	}
	task.CheckByPinged = true
	if CheckByDue(task, testNow) {
		t.Fatal("pinged check-by never re-pings")
	}
	task.CheckByPinged = false
	task.Wake.CheckBy = future(1)
	if CheckByDue(task, testNow) {
		t.Fatal("future check-by is not due")
	}
}

func TestStateLabelAndTag(t *testing.T) {
	pairs := []struct {
		state, typ, label, tag string
	}{
		{StateOpen, TypeReminder, "reminder set", TagReminder},
		{StateOpen, TypeWaiting, "waiting", TagWaiting},
		{StateNeedsYou, TypeReminder, "needs you", TagNeedsYou},
		{StateBroken, TypeWaiting, "broken", TagBroken},
		{StateDone, TypeReminder, "done", ""},
		{StateDropped, TypeReminder, "dropped", ""},
	}
	for _, state := range []string{StateCreating, StateOpen} {
		pairs = append(pairs, struct{ state, typ, label, tag string }{state, TypeWorking, "working", TagWorking})
	}
	for _, p := range pairs {
		task := &Task{State: p.state, Type: p.typ}
		if got := StateLabel(task); got != p.label {
			t.Errorf("%s/%s: label %q, want %q", p.state, p.typ, got, p.label)
		}
		if got := StateTag(task); got != p.tag {
			t.Errorf("%s/%s: tag %q, want %q", p.state, p.typ, got, p.tag)
		}
	}
}
