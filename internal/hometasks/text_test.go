package hometasks

import (
	"strings"
	"testing"
	"unicode/utf8"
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

func TestThreadNameIsTheTitleWithinTheLimit(t *testing.T) {
	for _, title := range []string{"Uber refund", strings.Repeat("x", ThreadNameMax)} {
		task := textTask()
		task.Title = title
		if name := ThreadName(task); name != title {
			t.Fatalf("thread name must be the title %q: %q", title, name)
		}
	}
	long := textTask()
	long.Title = strings.Repeat("x", 300)
	if n := ThreadName(long); len([]rune(n)) > ThreadNameMax {
		t.Fatalf("thread name over Discord's %d-char limit: %d", ThreadNameMax, len([]rune(n)))
	}
}

func TestActionNonceWithinDiscordLimit(t *testing.T) {
	// Discord's Create Message documents nonce as "up to 25 characters";
	// a longer nonce is rejected with a 400, which would surface as a
	// task fault on every posting path.
	for _, phase := range []string{"starter", "first", "reminder", "ping", "by", "job-fault"} {
		n := ActionNonce("t0123456789abcdef", phase)
		if len(n) > 25 {
			t.Fatalf("nonce for %q is %d chars; Discord rejects >25", phase, len(n))
		}
		if n == "" {
			t.Fatalf("nonce for %q must not be empty", phase)
		}
	}
}

func TestThreadNameTruncatesOnRuneBoundary(t *testing.T) {
	task := textTask()
	// Multi-byte title: byte-wise truncation can split a rune, producing
	// invalid UTF-8 that Discord rejects.
	task.Title = strings.Repeat("é", ThreadNameMax+5)
	name := ThreadName(task)
	if !utf8.ValidString(name) {
		t.Fatalf("thread name must be valid UTF-8: %q", name)
	}
	if got := len([]rune(name)); got > ThreadNameMax {
		t.Fatalf("thread name over %d chars: %d", ThreadNameMax, got)
	}
	if !strings.HasSuffix(name, "é…") {
		t.Fatalf("a cut title must show it: %q", name)
	}
}

func TestClipMessageBoundsLongBodies(t *testing.T) {
	long := strings.Repeat("word ", 1000)
	clipped := ClipMessage(long)
	if got := len([]rune(clipped)); got > MaxMessageChars {
		t.Fatalf("clipped message over %d chars: %d", MaxMessageChars, got)
	}
	if !strings.Contains(clipped, "full text") {
		t.Fatal("clip must tell the reader where the full text lives")
	}
	short := "nothing to clip"
	if ClipMessage(short) != short {
		t.Fatal("short messages pass through unchanged")
	}
	mb := ClipMessage(strings.Repeat("é", MaxMessageChars+50))
	if !utf8.ValidString(mb) || len([]rune(mb)) > MaxMessageChars {
		t.Fatal("clip must stay rune-safe on multi-byte content")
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
	prompt := JobPrompt(task, ThreadURL("g1", task.ThreadID), "check the nightly build")
	for _, want := range []string{task.ID, "track_task", "finish", "[SILENT]", "check the nightly build"} {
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
