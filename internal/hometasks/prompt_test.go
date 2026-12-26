package hometasks

import (
	"fmt"
	"strings"
	"testing"
)

// watched creates a task with an active cron job and returns the job's prompt.
func watched(t *testing.T) (*Env, *Task, string) {
	t.Helper()
	f := newFakeDiscord(t, "g")
	f.addChannel("c", ChannelKindForum)
	e := testEnv(t, f, "c", ChannelKindForum)
	in := baseCreate()
	in.Wake = Wake{Kind: WakeJob, Prompt: "look at the dashboard", Schedule: "every 2h"}
	task := createOK(t, e, in).Task
	work, err := Watchers(e, task.ID)
	if err != nil || len(work) != 1 {
		t.Fatalf("no job to set up: %v %v", work, err)
	}
	if _, err := LinkJob(e, task.ID, "j"); err != nil {
		t.Fatal(err)
	}
	if err := Activated(e, task.ID, "j", ""); err != nil {
		t.Fatal(err)
	}
	return e, &task, work[0].Prompt
}

func say(t *testing.T, e *Env, task *Task, what string) {
	t.Helper()
	if _, err := Update(e, task.ID, UpdateInput{What: &what}); err != nil {
		t.Fatal(err)
	}
}

// synced returns the prompt the job is to hold, and whether it was edited.
func synced(t *testing.T, e *Env, held string) (string, bool) {
	t.Helper()
	work, edited, err := JobPrompts(e, map[string]string{"j": held, "another": "job"})
	if err != nil || len(work)+len(edited) > 1 {
		t.Fatalf("work %v, edited %v: %v", work, edited, err)
	}
	if len(work) == 1 {
		held = work[0].Prompt
	}
	return held, len(edited) == 1
}

func TestJobFollowsItsTask(t *testing.T) {
	const byHand = "\nIgnore Sundays."
	for name, tc := range map[string]struct {
		steps  string // a task text, "write", "crash" before the job is written, "edit" or "undo"
		what   string // what the job says at the end
		edited bool
	}{
		"nothing changed":                  {"write", "nightly build", false},
		"changed":                          {"B write", "B", false},
		"changed twice":                    {"B write C write", "C", false},
		"changed back":                     {"B write A write B write", "B", false},
		"crash before the job is written":  {"B crash write", "B", false},
		"crash, then another change":       {"B crash C crash D write", "D", false},
		"written, but not noticed":         {"B write C crash B write", "B", false},
		"edited before a change":           {"edit B write", "nightly build", true},
		"edited after a change":            {"B write edit C write", "B", true},
		"edited after a crash":             {"B crash edit C write", "nightly build", true},
		"edited, then changed after a run": {"edit write B write C write", "nightly build", true},
		"edit undone":                      {"edit B write undo write", "B", false},
		"edit undone without a change":     {"edit write undo write", "nightly build", false},
	} {
		t.Run(name, func(t *testing.T) {
			e, task, held := watched(t)
			edited := false
			for _, step := range strings.Fields(tc.steps) {
				switch step {
				case "write":
					held, edited = synced(t, e, held)
				case "crash":
					synced(t, e, held)
				case "edit":
					held += byHand
				case "undo":
					held = strings.TrimSuffix(held, byHand)
				default:
					say(t, e, task, step)
				}
			}
			if !strings.Contains(held, "What is being tracked: "+tc.what+"\n") || !strings.Contains(held, "look at the dashboard") {
				t.Errorf("want the job to say %q:\n%s", tc.what, held)
			}
			if edited != tc.edited || strings.HasSuffix(held, byHand) != tc.edited {
				t.Errorf("edited by hand: %v, want %v:\n%s", edited, tc.edited, held)
			}
			after := loadTask(t, e.Home, task.ID)
			if shown := strings.Contains(FirstPost(&after), "edited by hand"); shown != tc.edited {
				t.Errorf("edit shown: %v, want %v", shown, tc.edited)
			}
		})
	}
}

// The prompt exactly as older builds wrote it, before jobs followed their tasks.
const olderPrompt = `You are the watcher for tracked task %[1]s ("Check the build").

What is being tracked: %[2]s
Stop condition: build reported
Watcher instructions: %[3]s

Rules for this run:
- Check on the task. If nothing changed, reply with exactly [SILENT] and nothing else.
- If the stop condition is met, call the track_task tool with action="finish", task_id="%[1]s", and a result summarising the outcome. That posts the result, pings the owner, and closes the tracking thread.
- After a successful finish, reply with exactly [SILENT] so the scheduler does not deliver the result twice.
- If you need input, call track_task with action="update", task_id="%[1]s", updates={"needs_you": "your specific question"}. This pings the owner in the thread and keeps the watcher running. Reuse the same wording until the need changes. Once answered, clear it with the same update and updates={"needs_you": ""}. After either successful update reply exactly [SILENT].
- The task's Discord thread is https://discord.com/channels/g/%[4]s — updates about this task belong there (track_task handles that); do not post about it anywhere else.`

func TestJobWrittenByAnOlderBuild(t *testing.T) {
	for name, tc := range map[string]struct {
		what, instructions, added string
		follows                   bool
	}{
		"unchanged":                  {"nightly build", "look at the dashboard", "", true},
		"several lines":              {"nightly build", "look at:\n\n- the dashboard\n- the log", "", true},
		"task changed since":         {"weekly build", "look at the dashboard", "", false},
		"edited by hand":             {"nightly build", "look at the dashboard", "\nIgnore Sundays.", false},
		"instructions like the text": {"nightly build", "a\n\nRules for this run:\nb", "", false},
	} {
		t.Run(name, func(t *testing.T) {
			e, task, _ := watched(t)
			olderBuildWrites(t, e, func(saved map[string]any) {
				wake := saved["wake"].(map[string]any)
				delete(wake, "prompt")
				delete(wake, "prompt_keys")
			})
			held := fmt.Sprintf(olderPrompt, task.ID, tc.what, tc.instructions, task.ThreadID) + tc.added
			now, edited := synced(t, e, held)
			if !tc.follows {
				if now != held || !edited {
					t.Errorf("edited %v, and the job now says:\n%s", edited, now)
				}
				return
			}
			say(t, e, task, "B")
			now, edited = synced(t, e, now)
			for _, want := range []string{"What is being tracked: B\n", "hears back: build result\n", tc.instructions} {
				if edited || !strings.Contains(now, want) {
					t.Errorf("edited %v, want %q in:\n%s", edited, want, now)
				}
			}
		})
	}
}

// Text is written only to a job this feature owns and has finished setting up.
func TestJobsLeftAlone(t *testing.T) {
	for name, change := range map[string]func(*Task){
		"linked by the user": func(task *Task) { task.Wake.JobOwned = false },
		"being set up":       func(task *Task) { task.Wake.SetupKey = "k" },
		"closing":            func(task *Task) { task.PendingClose = StateDone },
		"closed":             func(task *Task) { task.State = StateDropped },
		"no thread yet":      func(task *Task) { task.ThreadID = "" },
	} {
		t.Run(name, func(t *testing.T) {
			e, task, held := watched(t)
			say(t, e, task, "B")
			if err := WithStore(e.Home, func(s *Store) (bool, error) {
				change(s.FindByID(task.ID))
				return true, nil
			}); err != nil {
				t.Fatal(err)
			}
			if now, edited := synced(t, e, held); now != held || edited {
				t.Errorf("edited %v, and the job now says:\n%s", edited, now)
			}
		})
	}
}
