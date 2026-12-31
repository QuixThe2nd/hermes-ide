package hometasks

import (
	"encoding/json"
	"os"
	"strings"
	"testing"
)

const savedSecret = "hunter2-FAKE"

func legacyEnv(t *testing.T) (*fakeDiscord, *Env) {
	f := newFakeDiscord(t, "g")
	f.addChannel("c", ChannelKindForum)
	return f, testEnv(t, f, "c", ChannelKindForum)
}

// olderBuildWrites changes the store file the way a build before the redaction
// did: it dropped fields it did not know.
func olderBuildWrites(t *testing.T, e *Env, change func(map[string]any)) {
	t.Helper()
	raw, err := os.ReadFile(StorePath(e.Home))
	if err != nil {
		t.Fatal(err)
	}
	var file map[string]any
	if err := json.Unmarshal(raw, &file); err != nil {
		t.Fatal(err)
	}
	delete(file, "redacted")
	for _, task := range file["tasks"].([]any) {
		change(task.(map[string]any))
	}
	if raw, err = json.Marshal(file); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(StorePath(e.Home), raw, 0o600); err != nil {
		t.Fatal(err)
	}
}

func noSecret(t *testing.T, e *Env, posted []fakeMessage) {
	t.Helper()
	raw, err := os.ReadFile(StorePath(e.Home))
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(raw), savedSecret) {
		t.Errorf("still saved: %s", raw)
	}
	for _, m := range posted {
		if strings.Contains(m.Content, savedSecret) {
			t.Errorf("still shown: %s", m.Content)
		}
	}
}

// The error an older build saved is dropped the next time the store is read,
// whether or not the job can be checked, and it does not ping again.
func TestErrorSavedByOlderBuild(t *testing.T) {
	const raw, clean = "GET https://ci:" + savedSecret + "@ci: refused", "GET https://ci:***@ci: refused"
	existing, owned := Wake{Kind: WakeExistingJob, JobID: "j"}, Wake{Kind: WakeJob, Prompt: "watch", Schedule: "1h"}
	failing := func(err string) map[string]JobFacts {
		return map[string]JobFacts{"j": with(healthyJob(), func(j *JobFacts) { j.LastStatus, j.LastError = "error", err })}
	}
	gone := map[string]JobFacts{"j": {LatestExecutionStatus: "failed", LatestExecutionError: raw}}
	undelivered := map[string]JobFacts{"j": with(healthyJob(), func(j *JobFacts) { j.LastDeliveryError = raw })}
	for name, tc := range map[string]struct {
		wake          Wake
		before, after map[string]JobFacts
		pingOwed      bool
		cause         string
	}{
		"still failing":   {existing, failing(raw), failing(clean), false, "its cron job is failing and has no scheduled retry: " + clean},
		"ping still owed": {existing, failing(raw), failing(clean), true, "its cron job is failing and has no scheduled retry: " + clean},
		"job not checked": {existing, undelivered, nil, false, "its cron job's last delivery failed"},
		"job gone":        {existing, gone, nil, false, "its cron job is gone; last error"},
		"setup pending":   {owned, nil, nil, false, "watcher setup failed"},
	} {
		t.Run(name, func(t *testing.T) {
			f, e := legacyEnv(t)
			in := baseCreate()
			in.Wake = tc.wake
			task := createOK(t, e, in).Task
			if tickOK(t, e, tc.before); tc.wake.Kind == WakeJob {
				if err := WatcherError(e, task.ID, raw); err != nil {
					t.Fatal(err)
				}
			}
			olderBuildWrites(t, e, func(task map[string]any) {
				if tc.pingOwed {
					delete(task, "fault_pinged")
					task["faults"] = map[string]any{task["fault_key"].(string): false}
				}
			})
			posted := f.messages(task.ThreadID)
			if len(posted) != 2 || !strings.Contains(posted[0].Content, savedSecret) {
				t.Fatalf("not what an older build leaves: %v", posted)
			}
			for range 2 {
				tickOK(t, e, tc.after)
			}
			after := loadTask(t, e.Home, task.ID)
			if after.State != StateBroken || after.FaultCause != tc.cause {
				t.Errorf("%s with cause %q, want %q", after.State, after.FaultCause, tc.cause)
			}
			if problems := shows(f, e, after); problems != nil {
				t.Error(problems)
			}
			now := f.messages(task.ThreadID)
			if pinged := len(now) > 2; pinged {
				t.Errorf("pinged again: %v", now[2:])
			}
			noSecret(t, e, now[:1])
		})
	}
}

// A failed create is recorded as the reason the task was dropped.
func TestReasonSavedByOlderBuild(t *testing.T) {
	for name, closed := range map[string]bool{"closed": true, "still closing": false} {
		t.Run(name, func(t *testing.T) {
			f, e := legacyEnv(t)
			task := createOK(t, e, baseCreate()).Task
			olderBuildWrites(t, e, func(task map[string]any) {
				task["close_reason"] = "cron job creation failed: GET https://ci:" + savedSecret + "@ci"
				if closed {
					task["state"] = StateDropped
				} else {
					task["pending_close"] = StateDropped
				}
			})
			if _, err := Removals(e, ""); err != nil { // all that runs once every task is closed
				t.Fatal(err)
			}
			noSecret(t, e, nil)
			tickOK(t, e, nil)
			noSecret(t, e, f.messages(task.ThreadID))
			if after := loadTask(t, e.Home, task.ID); after.State != StateDropped || after.CloseReason != "cron job creation failed" {
				t.Errorf("state %q, reason %q", after.State, after.CloseReason)
			}
		})
	}
}
