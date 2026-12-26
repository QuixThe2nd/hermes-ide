package hometasks

import (
	"strings"
	"testing"
)

// longText needs two UTF-16 units per character, as Discord may count them.
var longText = strings.Repeat("🧱", 1500)

// everyFault is every cause at once, each with a long error.
func everyFault() (faults []Fault) {
	for _, kind := range faultKinds {
		faults = append(faults, faultOf(kind.key, longText))
	}
	return faults
}

// missingCauses lists the causes text does not name.
func missingCauses(text string) (missing []string) {
	for _, kind := range faultKinds {
		if !strings.Contains(text, kind.text) {
			missing = append(missing, kind.key)
		}
	}
	return missing
}

var lengthen = map[string]func(*Task){
	"title":          func(t *Task) { t.Title = longText },
	"what":           func(t *Task) { t.What = longText },
	"hear_back":      func(t *Task) { t.HearBack = longText },
	"stop_condition": func(t *Task) { t.StopCondition = longText },
	"all": func(t *Task) {
		t.Title, t.What, t.HearBack, t.StopCondition = longText, longText, longText, longText
	},
}

func TestLongTextsKeepTheDisplayUseful(t *testing.T) {
	for name, lengthen := range lengthen {
		for _, broken := range []bool{false, true} {
			task := textTask()
			task.Wake = Wake{Kind: WakeJob, JobID: "j", PromptEdited: true}
			lengthen(task)
			if broken {
				task.State, task.FaultCause = StateBroken, causesText(everyFault())
			}
			post, starter := ClipMessage(FirstPost(task)), ClipMessage(StarterMessage(task))
			for _, want := range []string{TaskIDMarker(task.ID), "** — " + StateLabel(task) + "\n", "edited by hand"} {
				if !strings.Contains(post, want) {
					t.Errorf("long %s, broken %v: opening post lost %q", name, broken, want)
				}
			}
			if !broken {
				if !strings.Contains(starter, "** — "+StateLabel(task)) {
					t.Errorf("long %s: starter lost the state", name)
				}
				continue
			}
			if missing := missingCauses(post); missing != nil {
				t.Errorf("long %s: opening post lost %v", name, missing)
			}
			if missing := missingCauses(starter); missing != nil {
				t.Errorf("long %s: starter lost %v", name, missing)
			}
		}
	}
}

func TestLongTextsKeepThePingsReason(t *testing.T) {
	const due = "2026-12-25T09:00:00Z"
	for name, lengthen := range lengthen {
		task := textTask()
		task.Wake = Wake{Kind: WakeCheckBy, CheckBy: due}
		lengthen(task)
		for message, wants := range map[string][]string{
			ReminderMessage(task, due, false):                       {"Reminder: "},
			ReminderMessage(task, due, true):                        {"Reminder: ", "was due " + zoned(due), "late after downtime"},
			NeedsYouMessage(task):                                   {"needs you: its check-by time (" + zoned(due) + ") passed"},
			FinishMessage(task, "the build is green. "+longText):    {"done", "the build is green"},
			FaultMessage(task, faultOf(FaultJobPaused, "").Cause):   {"is broken: its cron job is paused"},
			FaultMessage(task, causesText(everyFault())):            {"is broken: ", "fix the cron job or drop the task"},
			FaultMessage(task, faultOf(faultSetup, longText).Cause): {"is broken: watcher setup failed: "},
		} {
			// A ping carries a marker for each action it delivers.
			sent := markedContent(message, []string{"1", "2", "3", "4", "5"})
			for _, want := range append(wants, OwnerPing(task.OwnerID)) {
				if !strings.Contains(sent, want) {
					t.Errorf("long %s: %.40q lost %q", name, message, want)
				}
			}
		}
		if missing := missingCauses(markedContent(FaultMessage(task, causesText(everyFault())), []string{"1"})); missing != nil {
			t.Errorf("long %s: ping lost %v", name, missing)
		}
		if !strings.Contains(markedContent(DropMessage(task), []string{"1"}), "dropped without a result") {
			t.Errorf("long %s: the drop note does not say so", name)
		}
	}
}
