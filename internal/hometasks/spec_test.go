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
