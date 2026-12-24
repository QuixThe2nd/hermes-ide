package hometasks

import (
	"strings"
	"testing"
)

func textTask() *Task {
	return &Task{
		ID: "t0123456789abcdef", Title: "Uber refund", Type: TypeWaiting,
		What: "Uber support case #4471", HearBack: "when support replies",
		StopCondition: "refund confirmed or denied",
		State:         StateOpen,
		OwnerID:       "owner-1",
		Wake:          Wake{Kind: WakeDue, DueAt: "2026-12-25T09:00:00Z"},
	}
}

func TestThreadNameHasStateAndLimit(t *testing.T) {
	name := ThreadName(textTask())
	if !strings.Contains(name, "Uber refund") || !strings.Contains(name, "waiting") {
		t.Fatalf("thread name must carry title + state: %q", name)
	}
	long := textTask()
	long.Title = strings.Repeat("x", 300)
	if n := ThreadName(long); len([]rune(n)) > ThreadNameMax {
		t.Fatalf("thread name over Discord's %d-char limit: %d", ThreadNameMax, len([]rune(n)))
	}
}

func TestFirstPostCarriesTaskIDAndContract(t *testing.T) {
	task := textTask()
	post := FirstPost(task)
	for _, want := range []string{task.ID, task.What, task.HearBack, task.StopCondition} {
		if !strings.Contains(post, want) {
			t.Fatalf("first post must carry %q:\n%s", want, post)
		}
	}
}

func TestReminderMessagePingsOwner(t *testing.T) {
	msg := ReminderMessage(textTask(), "2026-12-25T09:00:00Z", false)
	if !strings.Contains(msg, "<@owner-1>") {
		t.Fatalf("reminder must ping the owner: %q", msg)
	}
	late := ReminderMessage(textTask(), "2026-12-25T09:00:00Z", true)
	if !strings.Contains(late, "<@owner-1>") || late == msg {
		t.Fatal("late reminder must still ping and be marked late")
	}
}

func TestFinishPingsDropDoesNot(t *testing.T) {
	if !strings.Contains(FinishMessage(textTask(), "all good"), "<@owner-1>") {
		t.Fatal("finish must ping the owner")
	}
	if strings.Contains(DropMessage(textTask()), "<@") {
		t.Fatal("drop must not ping — closing quietly is the point")
	}
}

func TestOwnerPingUnknown(t *testing.T) {
	if OwnerPing("") != "" {
		t.Fatal("unknown owner renders no mention, not a broken one")
	}
}

func TestFaultMessagePings(t *testing.T) {
	msg := FaultMessage(textTask(), "its cron job is paused")
	if !strings.Contains(msg, "<@owner-1>") || !strings.Contains(msg, "paused") {
		t.Fatalf("fault must ping and carry the cause: %q", msg)
	}
}

func TestJobPromptContract(t *testing.T) {
	task := textTask()
	prompt := JobPrompt(task, ThreadURL("g1", task.ThreadID))
	for _, want := range []string{task.ID, "track_task", "finish", "[SILENT]"} {
		if !strings.Contains(prompt, want) {
			t.Fatalf("job prompt must carry %q:\n%s", want, prompt)
		}
	}
}

func TestThreadURLShape(t *testing.T) {
	if got := ThreadURL("g1", "th2"); got != "https://discord.com/channels/g1/th2" {
		t.Fatalf("thread url: %q", got)
	}
}
