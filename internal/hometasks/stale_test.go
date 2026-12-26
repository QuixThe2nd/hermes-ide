package hometasks

import (
	"net/http"
	"strings"
	"testing"
	"time"
)

func incidentPings(f *fakeDiscord, threadID string) (n int) {
	for _, m := range f.messages(threadID) {
		if strings.Contains(m.Content, " is broken: ") {
			n++
		}
	}
	return n
}

// Two ticks can overlap, or a killed gateway's child can outlive it, so facts
// may be used out of the order in which they were read. Each step gives the
// minute its facts were read, then what the task must show after using them.
func TestFactsOutOfOrder(t *testing.T) {
	read := func(minute int) string {
		return testNow.Add(time.Duration(minute-60) * time.Minute).Format(time.RFC3339Nano)
	}
	healthy := jobAt("completed", testNow.Add(-24*time.Hour))
	paused := with(healthy, func(j *JobFacts) { j.Paused = true })
	disabled := with(healthy, func(j *JobFacts) { j.Enabled = false })
	failed := jobAt("failed", testNow.Add(-24*time.Hour))
	type step struct {
		at    string
		facts JobFacts
		fault string
		pings int
	}
	for name, steps := range map[string][]step{
		"old healthy facts in an incident": {
			{read(2), paused, FaultJobPaused, 1}, {read(1), healthy, FaultJobPaused, 1},
			{read(3), paused, FaultJobPaused, 1}, {read(4), healthy, "", 1}},
		"old faulty facts on a healthy job": {
			{read(2), healthy, "", 0}, {read(1), paused, "", 0}, {read(3), healthy, "", 0}, {read(4), paused, FaultJobPaused, 1}},
		"old faulty facts after the recovery": {
			{read(1), paused, FaultJobPaused, 1}, {read(3), healthy, "", 1}, {read(2), paused, "", 1}},
		"another cause from before the incident": {
			{read(2), paused, FaultJobPaused, 1}, {read(1), disabled, FaultJobPaused, 1}},
		"a failed read from before": {
			{read(2), healthy, "", 0}, {read(1), JobFacts{Unavailable: true}, "", 0}},
		"older than the last look, newer than the incident": {
			{read(1), paused, FaultJobPaused, 1}, {read(3), paused, FaultJobPaused, 1}, {read(2), healthy, FaultJobPaused, 1}},
		"older than a look that settled nothing": {
			{read(1), failed, FaultJobFailing, 1}, {read(3), healthy, FaultJobFailing, 1}, {read(2), disabled, FaultJobFailing, 1}},
		"read at the same moment": {
			{read(2), paused, FaultJobPaused, 1}, {read(2), healthy, "", 1}},
		"read at an unknown time": {
			{read(2), paused, FaultJobPaused, 1}, {"", healthy, "", 1}},
		"clock set back": {
			{read(120), paused, FaultJobPaused, 1}, {read(1), healthy, "", 1}, {read(2), paused, FaultJobPaused, 2}},
		"clock set back a little in an incident": {
			{read(61), paused, FaultJobPaused, 1}, {read(59), healthy, FaultJobPaused, 1}, {read(62), healthy, "", 1}},
	} {
		t.Run(name, func(t *testing.T) {
			f, e := legacyEnv(t)
			in := baseCreate()
			in.Wake = Wake{Kind: WakeExistingJob, JobID: "j"}
			task := createOK(t, e, in).Task
			for i, s := range steps {
				s.facts.CheckedAt = s.at
				tickOK(t, e, map[string]JobFacts{"j": s.facts})
				after := loadTask(t, e.Home, task.ID)
				if pings := incidentPings(f, task.ThreadID); after.FaultKey != s.fault || pings != s.pings {
					t.Errorf("step %d: fault %q with %d pings, want %q with %d", i+1, after.FaultKey, pings, s.fault, s.pings)
				}
				if problems := shows(f, e, after); problems != nil {
					t.Errorf("step %d: %v", i+1, problems)
				}
			}
		})
	}
}

// A tick can read a watcher while it is still paused for its setup, and use
// those facts once it runs.
func TestFactsFromBeforeActivation(t *testing.T) {
	f, e := legacyEnv(t)
	in := baseCreate()
	in.Wake = Wake{Kind: WakeJob, Schedule: "every 1h", Prompt: "check"}
	task := createOK(t, e, in).Task
	if _, err := LinkJob(e, task.ID, "j"); err != nil {
		t.Fatal(err)
	}
	if err := Activated(e, task.ID, "j", past(2)); err != nil {
		t.Fatal(err)
	}
	paused := with(healthyJob(), func(j *JobFacts) { j.Paused = true })
	for _, step := range []struct {
		at    string
		fault string
		pings int
	}{{past(3), "", 0}, {past(1), FaultJobPaused, 1}} {
		paused.CheckedAt = step.at
		tickOK(t, e, map[string]JobFacts{"j": paused})
		after := loadTask(t, e.Home, task.ID)
		if pings := incidentPings(f, task.ThreadID); after.FaultKey != step.fault || pings != step.pings {
			t.Errorf("read at %s: fault %q with %d pings, want %q with %d", step.at, after.FaultKey, pings, step.fault, step.pings)
		}
	}
}

// The first tick stalls in Discord while a second one reads and uses newer
// facts, then goes on with its own.
func TestOverlappingTicks(t *testing.T) {
	healthy := with(healthyJob(), func(j *JobFacts) { j.CheckedAt = past(2) })
	paused := with(healthy, func(j *JobFacts) { j.Paused = true })
	at := func(j JobFacts, hours int) map[string]JobFacts {
		j.CheckedAt = past(hours)
		return map[string]JobFacts{"j": j}
	}
	for name, tc := range map[string]struct {
		before, first, second map[string]JobFacts
		fault                 string
		pings                 int
	}{
		"job paused meanwhile":  {at(healthy, 4), at(healthy, 3), at(paused, 2), FaultJobPaused, 1},
		"job resumed meanwhile": {at(paused, 4), at(paused, 3), at(healthy, 2), "", 1},
		"pause came and went":   {at(healthy, 4), at(paused, 3), at(healthy, 2), "", 0},
		"resumed for a moment":  {at(paused, 4), at(healthy, 3), at(paused, 2), FaultJobPaused, 1},
	} {
		for kindName, kind := range map[string]int{"forum": ChannelKindForum, "text": ChannelKindText} {
			t.Run(name+"/"+kindName, func(t *testing.T) {
				f := newFakeDiscord(t, "g")
				f.addChannel("c", kind)
				e := testEnv(t, f, "c", kind)
				in := baseCreate()
				in.Wake = Wake{Kind: WakeExistingJob, JobID: "j"}
				task := createOK(t, e, in).Task
				what := "nightly build and its tests"
				if _, err := Update(e, task.ID, UpdateInput{What: &what}); err != nil {
					t.Fatal(err) // shows compares edited posts only
				}
				tickOK(t, e, tc.before)
				overlapped := false
				f.Before = func(_ http.ResponseWriter, method, path string, _ []byte) bool {
					if method == "GET" && strings.HasSuffix(path, "/channels/"+task.ThreadID) && !overlapped {
						overlapped = true
						tickOK(t, e, tc.second)
					}
					return false
				}
				tickOK(t, e, tc.first)
				tickOK(t, e, tc.second)
				after := loadTask(t, e.Home, task.ID)
				if pings := incidentPings(f, task.ThreadID); !overlapped || after.FaultKey != tc.fault || pings != tc.pings {
					t.Errorf("overlapped %v: fault %q with %d pings, want %q with %d", overlapped, after.FaultKey, pings, tc.fault, tc.pings)
				}
				if problems := shows(f, e, after); problems != nil {
					t.Error(problems)
				}
			})
		}
	}
}
