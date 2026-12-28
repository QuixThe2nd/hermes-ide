package renamememory

import (
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"
)

var t0 = time.Date(2026, 9, 1, 12, 0, 0, 0, time.UTC)

func put(t *testing.T, path, content string) {
	t.Helper()
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, []byte(content), 0o644); err != nil {
		t.Fatal(err)
	}
}

func request(home string) Request {
	return Request{Home: home, Profile: "ops", Toolsets: []string{"memory", "file"}, Deliver: "discord:42"}
}

func plan(t *testing.T, req Request, now time.Time) Verdict {
	t.Helper()
	v, err := Plan(req, now)
	if err != nil {
		t.Fatalf("Plan: %v", err)
	}
	return v
}

func state(t *testing.T, home string) State {
	t.Helper()
	st, err := loadState(home)
	if err != nil {
		t.Fatal(err)
	}
	return st
}

// withRun reports what cron knows about the attempt that req's home records.
func withRun(t *testing.T, req Request, run Run) Request {
	t.Helper()
	run.JobName = state(t, req.Home).JobName
	req.Run = run
	return req
}

func TestFirstPlanBacksUpThenDescribesOneJob(t *testing.T) {
	home := t.TempDir()
	put(t, filepath.Join(home, "memories", "MEMORY.md"), "Runs Hermes IDE")
	v := plan(t, request(home), t0)
	if v.Job == nil || v.Settled {
		t.Fatalf("want a job, got %+v", v)
	}
	if v.Job.Schedule != "2026-09-01T12:01:00Z" || v.Job.Deliver != "discord:42" {
		t.Errorf("schedule %q deliver %q", v.Job.Schedule, v.Job.Deliver)
	}
	if v.Job.FailureDeliver == nil || *v.Job.FailureDeliver != "local" {
		t.Errorf("a failure that will be retried must stay local")
	}
	if want := []string{"memory", "file", "no_mcp"}; !slices.Equal(v.Job.EnabledToolsets, want) {
		t.Errorf("toolsets %v, want %v", v.Job.EnabledToolsets, want)
	}
	st := state(t, home)
	if st.Status != StatusScheduled || st.Attempts != 1 || len(st.Backups) != 1 {
		t.Fatalf("state %+v", st)
	}
	saved, err := os.ReadFile(filepath.Join(st.Backups[0], "memories", "MEMORY.md"))
	if err != nil || string(saved) != "Runs Hermes IDE" {
		t.Errorf("backup %q, %v", saved, err)
	}
	if !strings.Contains(v.Job.Prompt, st.Backups[0]) {
		t.Errorf("the agent is not told where the backup is")
	}
}

func TestPlanCreatesAtMostOneJobAcrossConcurrentGateways(t *testing.T) {
	home := t.TempDir()
	var wg sync.WaitGroup
	jobs := make(chan *Job, 16)
	for range cap(jobs) {
		wg.Add(1)
		go func() {
			defer wg.Done()
			v, err := Plan(request(home), t0)
			if err != nil {
				t.Error(err)
			}
			if v.Job != nil {
				jobs <- v.Job
			}
		}()
	}
	wg.Wait()
	if len(jobs) != 1 {
		t.Fatalf("%d jobs, want 1", len(jobs))
	}
}

func TestRunOutcomes(t *testing.T) {
	later := t0.Add(2 * time.Minute)
	for name, tc := range map[string]struct {
		run    Run
		known  bool // the job id was recorded before this check
		now    time.Time
		status Status
	}{
		"completed":                {Run{JobID: "j", Job: "finished", Execution: "completed"}, true, later, StatusDone},
		"completed, record pruned": {Run{JobID: "j", Job: "missing", Execution: "completed"}, true, t0.AddDate(0, 1, 0), StatusDone},
		"still waiting":            {Run{JobID: "j", Job: "pending"}, true, later, StatusScheduled},
		"running for hours":        {Run{JobID: "j", Job: "expired", Execution: "running"}, true, t0.Add(5 * time.Hour), StatusScheduled},
		"failed":                   {Run{JobID: "j", Job: "finished", Execution: "failed", Error: "no model"}, true, later, StatusRetry},
		"interrupted":              {Run{JobID: "j", Job: "expired", Execution: "unknown"}, true, later, StatusRetry},
		"missed":                   {Run{JobID: "j", Job: "expired"}, true, later, StatusRetry},
		"deleted by the user":      {Run{JobID: "j", Job: "missing"}, true, later, StatusRemoved},
		"being created elsewhere":  {Run{Job: "missing"}, false, t0.Add(time.Second), StatusScheduled},
		"never created":            {Run{Job: "missing"}, false, t0.Add(time.Hour), StatusRetry},
		"stale view of the job":    {Run{Job: "missing"}, true, later, StatusScheduled},
	} {
		t.Run(name, func(t *testing.T) {
			req := request(t.TempDir())
			plan(t, req, t0)
			if tc.known {
				plan(t, withRun(t, req, Run{JobID: "j", Job: "pending"}), t0)
			}
			v := plan(t, withRun(t, req, tc.run), tc.now)
			st := state(t, req.Home)
			if st.Status != tc.status {
				t.Fatalf("status %q, want %q", st.Status, tc.status)
			}
			if v.Settled != tc.status.settled() || v.Job != nil {
				t.Errorf("verdict %+v for status %q", v, st.Status)
			}
			if tc.status.settled() {
				if again := plan(t, req, t0.AddDate(1, 0, 0)); !again.Settled || again.Job != nil {
					t.Errorf("a settled profile was planned again: %+v", again)
				}
			}
		})
	}
}

func TestFactsAboutAnEarlierAttemptAreIgnored(t *testing.T) {
	req := request(t.TempDir())
	plan(t, req, t0)
	stale := withRun(t, req, Run{JobID: "first", Job: "finished", Execution: "failed"})
	plan(t, stale, t0.Add(time.Minute))
	if v := plan(t, req, t0.Add(time.Hour)); v.Job == nil {
		t.Fatal("no second attempt")
	}
	plan(t, stale, t0.Add(time.Hour))
	if st := state(t, req.Home); st.Status != StatusScheduled || st.Attempts != 2 {
		t.Fatalf("the first attempt's failure was counted again: %+v", st)
	}
}

func TestFailedRunsStopAfterThreeAttempts(t *testing.T) {
	req := request(t.TempDir())
	now, created, last := t0, 0, Verdict{}
	for range 20 {
		last = plan(t, req, now)
		if last.Settled {
			break
		}
		if last.Job != nil {
			created++
			if final := last.Job.FailureDeliver == nil; final != (created == maxAttempts) {
				t.Errorf("attempt %d: failure reaches the user = %v", created, final)
			}
			if told := strings.Contains(last.Job.Prompt, "earlier attempt"); told != (created > 1) {
				t.Errorf("attempt %d: mentions an earlier attempt = %v", created, told)
			}
			last = plan(t, withRun(t, req, Run{JobID: "j", Job: "finished", Execution: "failed", Error: "boom"}), now)
			if created < maxAttempts {
				if v := plan(t, req, now); v.Job != nil {
					t.Fatalf("attempt %d was retried with no delay", created)
				}
			}
			if last.Settled {
				break
			}
		}
		now = now.Add(3 * time.Hour)
	}
	if created != maxAttempts || !last.Settled || !strings.Contains(last.Notice, "gave up") {
		t.Fatalf("%d jobs, last verdict %+v", created, last)
	}
	if st := state(t, req.Home); st.Status != StatusFailed || len(st.Backups) != maxAttempts || !strings.Contains(st.Error, "boom") {
		t.Fatalf("state %+v", st)
	}
}

func TestFailedBackupNeverStartsTheAgent(t *testing.T) {
	req := request(t.TempDir())
	put(t, filepath.Join(req.Home, "backups"), "a file where the backup folder belongs")
	now := t0
	for i := range maxAttempts {
		v := plan(t, req, now)
		if v.Job != nil || !strings.Contains(v.Notice, "backup failed") {
			t.Fatalf("attempt %d: %+v", i+1, v)
		}
		now = now.Add(3 * time.Hour)
	}
	if st := state(t, req.Home); st.Status != StatusFailed {
		t.Fatalf("state %+v", st)
	}
}

func TestUnreadableRecordNeverStartsARun(t *testing.T) {
	for name, content := range map[string]string{
		"corrupt":        "{",
		"newer version":  `{"version":2,"status":"scheduled"}`,
		"unknown status": `{"version":1,"status":"paused"}`,
		"empty":          "",
	} {
		t.Run(name, func(t *testing.T) {
			req := request(t.TempDir())
			put(t, statePath(req.Home), content)
			if v, err := Plan(req, t0); err == nil || v.Job != nil {
				t.Fatalf("verdict %+v, err %v", v, err)
			}
			if raw, _ := os.ReadFile(statePath(req.Home)); string(raw) != content {
				t.Errorf("the record was overwritten with %q", raw)
			}
		})
	}
}

func TestFreshProfileAndProfileWithoutToolsAreSettled(t *testing.T) {
	fresh := request(t.TempDir())
	put(t, statePath(fresh.Home), `{"version": 1, "status": "fresh"}`)
	if v := plan(t, fresh, t0); !v.Settled || v.Job != nil {
		t.Errorf("fresh: %+v", v)
	}
	toolless := request(t.TempDir())
	toolless.Toolsets = nil
	if v := plan(t, toolless, t0); !v.Settled || v.Job != nil {
		t.Errorf("no tools: %+v", v)
	}
	if v := plan(t, request(toolless.Home), t0); v.Job == nil {
		t.Errorf("a profile that gains tools later must still get its run: %+v", v)
	}
}

func TestBackupIsPrivateAndHoldsOnlyWhatTheAgentMayEdit(t *testing.T) {
	home, shared := t.TempDir(), t.TempDir()
	put(t, filepath.Join(home, "SOUL.md"), "persona")
	put(t, filepath.Join(home, "config.yaml"), "Hermes IDE")
	put(t, filepath.Join(home, "memories", "notes", "2026.md"), "nested")
	put(t, filepath.Join(home, "skills", "ops", "SKILL.md"), "clone QuixThe2nd/hermes-ide")
	put(t, filepath.Join(home, "skills", "ops", "other.md"), "Hermes Agent by Nous Research")
	put(t, filepath.Join(home, "skills", "ops", ".git", "log"), "Hermes IDE")
	put(t, filepath.Join(shared, "USER.md"), "linked")
	if err := os.Symlink(filepath.Join(shared, "USER.md"), filepath.Join(home, "memories", "USER.md")); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(filepath.Join(shared, "gone"), filepath.Join(home, "memories", "dangling.md")); err != nil {
		t.Fatal(err)
	}
	dest, err := backUp(home, 1, t0)
	if err != nil {
		t.Fatal(err)
	}
	var files []string
	err = filepath.WalkDir(filepath.Dir(dest), func(path string, d os.DirEntry, err error) error {
		if err != nil {
			return err
		}
		info, err := d.Info()
		if err != nil {
			return err
		}
		if info.Mode().Perm()&0o077 != 0 {
			t.Errorf("%s is readable by others: %v", path, info.Mode())
		}
		if d.Type().IsRegular() {
			rel, _ := filepath.Rel(dest, path)
			files = append(files, filepath.ToSlash(rel))
		}
		return nil
	})
	if err != nil {
		t.Fatal(err)
	}
	if want := []string{"SOUL.md", "memories/USER.md", "memories/notes/2026.md", "skills/ops/SKILL.md"}; !slices.Equal(files, want) {
		t.Errorf("backed up %v, want %v", files, want)
	}
}

func TestMissingRequestFieldsAreRejected(t *testing.T) {
	for _, req := range []Request{{Profile: "p", Deliver: "local"}, {Home: t.TempDir(), Deliver: "local"}, {Home: t.TempDir(), Profile: "p"}} {
		if v, err := Plan(req, t0); err == nil {
			t.Errorf("%+v accepted: %+v", req, v)
		}
	}
}
