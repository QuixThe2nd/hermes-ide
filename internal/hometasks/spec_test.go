package hometasks

import (
	"strings"
	"testing"
	"time"
)

func baseCreate() CreateInput {
	return CreateInput{
		Title:         "Check the build",
		Type:          TypeReminder,
		What:          "nightly build",
		HearBack:      "build result",
		StopCondition: "build reported",
		Wake:          Wake{Kind: WakeDue, DueAt: "2026-12-25T09:00:00Z"},
	}
}

func TestValidateCreateRefusesWakeless(t *testing.T) {
	in := baseCreate()
	in.Wake = Wake{}
	if err := ValidateCreate(in); err == nil {
		t.Fatal("wakeless create must be refused — a task that can never wake is a dead record")
	}
}

func TestValidateCreateTable(t *testing.T) {
	cases := []struct {
		name    string
		mutate  func(*CreateInput)
		wantErr string
	}{
		{"due ok", nil, ""},
		{"repeat ok", func(in *CreateInput) { in.Wake.RepeatEverySeconds = 3600 }, ""},
		{"repeat of a minute ok", func(in *CreateInput) { in.Wake.RepeatEverySeconds = 60 }, ""},
		{"repeat faster than the checks", func(in *CreateInput) { in.Wake.RepeatEverySeconds = 59 }, "at least 60 seconds"},
		{"negative repeat", func(in *CreateInput) { in.Wake.RepeatEverySeconds = -60 }, "at least 60 seconds"},
		{"job ok", func(in *CreateInput) { in.Wake = Wake{Kind: WakeJob} }, ""},
		{"existing job ok", func(in *CreateInput) { in.Wake = Wake{Kind: WakeExistingJob, JobID: "j1"} }, ""},
		{"existing job needs id", func(in *CreateInput) { in.Wake = Wake{Kind: WakeExistingJob} }, "job_id"},
		{"check_by ok", func(in *CreateInput) { in.Wake = Wake{Kind: WakeCheckBy, CheckBy: "2026-12-25T09:00:00Z"} }, ""},
		{"check_by needs time", func(in *CreateInput) { in.Wake = Wake{Kind: WakeCheckBy} }, "check_by"},
		{"due needs time", func(in *CreateInput) { in.Wake = Wake{Kind: WakeDue} }, "due"},
		{"unknown wake kind", func(in *CreateInput) { in.Wake = Wake{Kind: "someday"} }, "wake"},
		{"no title", func(in *CreateInput) { in.Title = "" }, "title"},
		{"no what", func(in *CreateInput) { in.What = "" }, "what"},
		{"bad type", func(in *CreateInput) { in.Type = "quest" }, "type"},
		{"bad type names the good ones", func(in *CreateInput) { in.Type = "quest" }, "reminder, waiting, working"},
		{"working ok", func(in *CreateInput) {
			in.Type, in.Progress, in.Wake = TypeWorking, "reading", Wake{Kind: WakeCheckBy, CheckBy: "2026-12-25T09:00:00Z"}
		}, ""},
		{"working with a due time", func(in *CreateInput) { in.Type = TypeWorking }, "check_by"},
		{"working with a job", func(in *CreateInput) { in.Type, in.Wake = TypeWorking, Wake{Kind: WakeJob} }, "check_by"},
		{"working without a wake", func(in *CreateInput) { in.Type, in.Wake = TypeWorking, Wake{} }, "expect to finish"},
		{"working without a time", func(in *CreateInput) { in.Type, in.Wake = TypeWorking, Wake{Kind: WakeCheckBy} }, "check_by"},
		{"progress on a reminder", func(in *CreateInput) { in.Progress = "reading" }, "progress"},
		{"bad due time", func(in *CreateInput) { in.Wake.DueAt = "soon-ish" }, "due_at"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			in := baseCreate()
			if tc.mutate != nil {
				tc.mutate(&in)
			}
			err := ValidateCreate(in)
			if tc.wantErr == "" {
				if err != nil {
					t.Fatalf("unexpected error: %v", err)
				}
				return
			}
			if err == nil || !strings.Contains(err.Error(), tc.wantErr) {
				t.Fatalf("want error containing %q, got %v", tc.wantErr, err)
			}
		})
	}
}

func TestParseDueTime(t *testing.T) {
	now := time.Date(2026, 12, 24, 12, 0, 0, 0, time.UTC)
	got, err := ParseDueTime("30m", now)
	if err != nil {
		t.Fatal(err)
	}
	if !got.Equal(now.Add(30 * time.Minute)) {
		t.Fatalf("30m from now: got %s", got)
	}
	if _, err := ParseDueTime("2h", now); err != nil {
		t.Fatal(err)
	}
	if _, err := ParseDueTime("2026-12-25T09:00:00Z", now); err != nil {
		t.Fatal(err)
	}
	if _, err := ParseDueTime("eventually", now); err == nil {
		t.Fatal("garbage time must be rejected")
	}
}

func TestNextID(t *testing.T) {
	a, b := NextID(), NextID()
	if a == b {
		t.Fatal("ids must be unique")
	}
	if len(a) != 17 || a[0] != 't' {
		t.Fatalf("id shape: %q", a)
	}
}

func TestRejectInvalidTaskTimes(t *testing.T) {
	for _, value := range []string{"1.5d", "7dd", "2h30d", "200000d", "106752d", "999999999999999999999d", "999999999999h", "-1d"} {
		if _, err := ParseDuration(value); err == nil {
			t.Errorf("accepted duration %q", value)
		}
		if _, err := ParseDueTime(value, testNow); err == nil {
			t.Errorf("accepted deadline %q", value)
		}
	}
	for _, value := range []string{"2026-01-01T12:00:00+24:00", "2026-01-01T12:00:00-01:60", "9999-12-31T23:00:00-02:00", "0000-01-01T00:00:00Z", "2026-01-01T1:00:00Z"} {
		if _, err := ParseTime(value); err == nil {
			t.Errorf("accepted timestamp %q", value)
		}
		if _, err := ParseDueTime(value, testNow); err == nil {
			t.Errorf("accepted update %q", value)
		}
	}
	if d, err := ParseDuration("106751d"); err != nil || d != 106751*24*time.Hour {
		t.Fatalf("last whole day: %v, %v", d, err)
	}
}
