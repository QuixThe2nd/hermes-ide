package injectionlabels

import (
	"fmt"
	"math"
	"slices"
	"strings"
	"unicode"
)

// This file states the trigger-row contract: the one line that opens the
// progress card of a turn the user did not start and says, in plain words,
// what did. A turn started by a real user message has no such line, so the
// user can always tell an answer from a wake.
//
// There are two steps, split where the data crosses a process boundary:
//
//   - NewTurnTrigger reads the completion events a turn delivers and keeps
//     only what the row needs. The producer calls it where the turn is
//     created and stores the result on the event, so nobody has to parse the
//     injected prompt later.
//   - TurnTrigger.Row renders the line, cleaning every caller-supplied word.
//
// Both are total: an unreadable event or trigger yields the generic line,
// never an error, because a display row must not be able to stop a turn or
// have its completion redelivered. Mirrored by turn_trigger_from_events and
// turn_trigger_row in gateway/context_injection_labels.py; the shared table
// (testdata/labels.json, "turn_trigger_event_cases" and
// "turn_trigger_row_cases") pins both.

// TriggerRowPrefix opens every trigger row. Mirrors TURN_TRIGGER_PREFIX.
const TriggerRowPrefix = "⏰ Started by: "

// Kinds of trigger that are not a plain fixed line. The delegation, command
// and watch kinds are the completion event's own type.
const (
	TriggerDelegation  = "async_delegation"
	TriggerCommand     = "completion"
	TriggerTaskFailure = "task_failure"
	TriggerPlugin      = "plugin"
	TriggerUnknown     = "unknown"
)

// genericTrigger is what the row says when nothing better is known. It
// claims only what is certain: the user did not send this turn's message.
const genericTrigger = "an automatic event, not a message"

// triggerLines holds the fixed wording per kind. Mirrors _TRIGGER_LINES.
var triggerLines = map[string]string{
	"watch_match":             "a background command printed something I was watching for",
	"watch_disabled":          "output watching was switched off for a background command",
	"watch_overflow_tripped":  "output watching was paused, too many matches at once",
	"watch_overflow_released": "output watching is back on",
	"loop":                    "scheduled /loop check",
	"goal":                    "continuing your goal",
	"restart":                 "picking up after a restart",
	"handoff":                 "this session was moved here from the command line",
	TriggerPlugin:             "a plugin",
}

// triggerNouns names the unit of work whose end started the turn. Mirrors
// _TRIGGER_NOUNS.
var triggerNouns = map[string]string{
	TriggerDelegation:  "background task",
	TriggerCommand:     "background command",
	TriggerTaskFailure: "one task in a background batch",
}

// Outcomes of one unit of background work.
const (
	OutcomeFinished = "finished"
	OutcomeFailed   = "failed"
	OutcomeStopped  = "stopped"
	OutcomeUnknown  = "unknown"
)

// delegationOutcomes maps a delegation status to its outcome; a status that
// is absent here (a recovered run whose owner died, a value from a newer
// version) is an unknown result, never a success. Mirrors
// _DELEGATION_OUTCOMES.
var delegationOutcomes = map[string]string{
	"completed":   OutcomeFinished,
	"success":     OutcomeFinished,
	"failed":      OutcomeFailed,
	"error":       OutcomeFailed,
	"timeout":     OutcomeFailed,
	"stalled":     OutcomeFailed,
	"rejected":    OutcomeFailed,
	"interrupted": OutcomeStopped,
	"cancelled":   OutcomeStopped,
}

// notedOutcomes lists, in display order, the outcomes a mixed group spells
// out after its count. Mirrors _NOTED_OUTCOMES.
var notedOutcomes = []struct{ outcome, format string }{
	{OutcomeFailed, "%d failed"},
	{OutcomeStopped, "%d stopped"},
	{OutcomeUnknown, "%d with unknown result"},
}

// triggerDetailLimit caps a description in code points, ellipsis included:
// long enough for the ~80 characters the tools ask callers for, short enough
// to stay one line of a chat card. Mirrors _TRIGGER_DETAIL_LIMIT.
const triggerDetailLimit = 100

// roleCronRun marks a manual cron run, whose goal text holds the job id.
const roleCronRun = "cron_run"

// TurnTrigger says what started a turn. It is stored on the turn's event and
// must survive a JSON round trip, because a queued event outlives a gateway
// restart. Description and Name stay raw here; Row cleans them.
type TurnTrigger struct {
	Kind        string   `json:"kind"`
	Outcomes    []string `json:"outcomes,omitempty"`
	Description string   `json:"description,omitempty"`
	ExitCode    *int     `json:"exit_code,omitempty"`
	Name        string   `json:"name,omitempty"`
}

// NewTurnTrigger derives the trigger of a turn that delivers events, primary
// first. Several events in one turn are counted; a description is kept only
// when there is exactly one, since no single one speaks for a group.
func NewTurnTrigger(events []map[string]any) TurnTrigger {
	events = dropCoveredNotices(events)
	if len(events) == 0 {
		return TurnTrigger{Kind: TriggerUnknown}
	}
	primary := events[0]
	kind, _ := primary["type"].(string)
	if triggerNouns[kind] == "" && !strings.HasPrefix(kind, "watch_") {
		return TurnTrigger{Kind: TriggerUnknown}
	}
	trigger := TurnTrigger{Kind: kind}
	if triggerNouns[kind] != "" {
		for _, event := range events {
			trigger.Outcomes = append(trigger.Outcomes, eventOutcomes(event)...)
		}
	}
	if len(events) > 1 {
		return trigger
	}
	trigger.Description = eventDescription(primary)
	if isTaskFailure(primary) {
		trigger.Kind = TriggerTaskFailure
	}
	if kind == TriggerCommand && trigger.Outcomes[0] == OutcomeFailed && primary["completion_reason"] != "failed_start" {
		if code, ok := wholeNumber(primary["exit_code"]); ok {
			trigger.ExitCode = &code
		}
	}
	return trigger
}

// Row renders the trigger as one card row. redact is the caller's secret
// scrub. It runs before anything is shortened, so a cut can never leave half
// a secret the scrub no longer recognises.
func (t TurnTrigger) Row(redact func(string) string) string {
	line, known := triggerLines[t.Kind]
	switch noun := triggerNouns[t.Kind]; {
	case noun != "":
		line = outcomeLine(noun, t.Outcomes, t.ExitCode)
	case !known:
		return TriggerRowPrefix + genericTrigger
	}
	if name := cleanDetail(t.Name, redact); t.Kind == TriggerPlugin && name != "" {
		line = "plugin " + name
	}
	if detail := cleanDetail(t.Description, redact); detail != "" {
		line += ": " + detail
	}
	return TriggerRowPrefix + line
}

// dropCoveredNotices removes an early "one task failed" notice when the
// finished batch it belongs to is delivered in the same turn: the batch
// result already counts that task.
func dropCoveredNotices(events []map[string]any) []map[string]any {
	finished := map[any]bool{}
	for _, event := range events {
		if id, ok := event["delegation_id"].(string); ok && !isTaskFailure(event) {
			finished[id] = true
		}
	}
	kept := make([]map[string]any, 0, len(events))
	for _, event := range events {
		id, _ := event["delegation_id"].(string)
		if event != nil && !(isTaskFailure(event) && finished[id]) {
			kept = append(kept, event)
		}
	}
	return kept
}

func isTaskFailure(event map[string]any) bool {
	return event["task_failure_notice"] == true
}

// eventOutcomes lists the outcome of every unit an event reports. A batch
// reports one per task: its top-level status says "completed" as soon as any
// task succeeded, which would hide the failures.
func eventOutcomes(event map[string]any) []string {
	if event["type"] == TriggerCommand {
		return []string{commandOutcome(event)}
	}
	var outcomes []string
	results, _ := event["results"].([]any)
	for _, result := range results {
		if entry, ok := result.(map[string]any); ok {
			outcomes = append(outcomes, delegationOutcome(entry["status"]))
		}
	}
	if len(outcomes) == 0 {
		outcomes = append(outcomes, delegationOutcome(event["status"]))
	}
	return outcomes
}

func delegationOutcome(status any) string {
	name, _ := status.(string)
	if outcome, ok := delegationOutcomes[name]; ok {
		return outcome
	}
	return OutcomeUnknown
}

// commandOutcome reads how a background command ended. A command adopted
// after a restart has no exit code to read, so its result stays unknown.
func commandOutcome(event map[string]any) string {
	switch event["completion_reason"] {
	case "killed":
		return OutcomeStopped
	case "failed_start":
		return OutcomeFailed
	case "lost":
		return OutcomeUnknown
	}
	switch code, ok := wholeNumber(event["exit_code"]); {
	case !ok:
		return OutcomeUnknown
	case code == 0:
		return OutcomeFinished
	default:
		return OutcomeFailed
	}
}

// eventDescription picks the human words for an event: the caller's short
// description, or for a delegation without one the first line of its goal.
// Commands have no fallback, because the only other text is the command
// itself.
func eventDescription(event map[string]any) string {
	if text, _ := event["description"].(string); strings.TrimSpace(text) != "" {
		return text
	}
	if event["type"] != TriggerDelegation || event["role"] == roleCronRun {
		return ""
	}
	return goalLine(unitGoal(event))
}

// unitGoal finds the goal the user would recognise. A batch over several
// goals is stored under a made-up summary goal, which is not in the list of
// real ones and must not be shown.
func unitGoal(event map[string]any) string {
	goal, _ := event["goal"].(string)
	goals, _ := event["goals"].([]any)
	if isTaskFailure(event) {
		return failedTaskGoal(event, goals)
	}
	if event["is_batch"] == true && !slices.Contains(goals, any(goal)) {
		return ""
	}
	return goal
}

func failedTaskGoal(event map[string]any, goals []any) string {
	results, _ := event["results"].([]any)
	if len(results) == 0 {
		return ""
	}
	entry, _ := results[0].(map[string]any)
	index, ok := wholeNumber(entry["task_index"])
	if !ok || index < 0 || index >= len(goals) {
		return ""
	}
	goal, _ := goals[index].(string)
	return goal
}

// goalLine is the first line of a goal with words on it, without the /goal
// command some delegations open with.
func goalLine(goal string) string {
	goal = strings.TrimSpace(goal)
	if rest, ok := strings.CutPrefix(goal, "/goal"); ok && strings.TrimLeft(rest, " \t\r\n") != rest {
		goal = strings.TrimSpace(rest)
	}
	line, _, _ := strings.Cut(goal, "\n")
	return strings.TrimSpace(line)
}

// wholeNumber reads an integer from a decoded JSON value or a Go caller's
// int. A bool or a fraction is not one.
func wholeNumber(v any) (int, bool) {
	switch n := v.(type) {
	case int:
		return n, true
	case float64:
		if n == math.Trunc(n) && math.Abs(n) < 1<<53 {
			return int(n), true
		}
	}
	return 0, false
}

// outcomeLine says how the units ended: "background task finished",
// "3 background commands finished (1 failed)".
func outcomeLine(noun string, outcomes []string, exitCode *int) string {
	counts := map[string]int{}
	for _, outcome := range outcomes {
		if outcome != OutcomeFinished && outcome != OutcomeFailed && outcome != OutcomeStopped {
			outcome = OutcomeUnknown
		}
		counts[outcome]++
	}
	total := len(outcomes)
	if total > 1 {
		noun = fmt.Sprintf("%d %ss", total, noun)
	}
	switch {
	case counts[OutcomeFinished] == total && total > 0:
		return noun + " finished"
	case counts[OutcomeStopped] == total && total > 0:
		return noun + " stopped"
	case counts[OutcomeFailed] == total && total > 0:
		if total == 1 && exitCode != nil {
			return fmt.Sprintf("%s failed (exit code %d)", noun, *exitCode)
		}
		return noun + " failed"
	case counts[OutcomeUnknown] == total:
		return noun + " ended, result unknown"
	}
	verb := "ended"
	if counts[OutcomeFinished] > 0 {
		verb = "finished"
	}
	var notes []string
	for _, noted := range notedOutcomes {
		if n := counts[noted.outcome]; n > 0 {
			notes = append(notes, fmt.Sprintf(noted.format, n))
		}
	}
	return fmt.Sprintf("%s %s (%s)", noun, verb, strings.Join(notes, ", "))
}

// detailNeutralizer defuses text that a chat client would act on: a backtick
// could close the card's code block, and "@", "<#" and "<!" start mentions.
// A zero-width space splits the mention without changing how it reads.
var detailNeutralizer = strings.NewReplacer(
	"`", "'", "@", "@\u200b", "<#", "<\u200b#", "<!", "<\u200b!")

// cleanDetail turns caller-supplied words into one safe, short line.
//
// The scrub runs twice on purpose. Line-anchored patterns ("password: …")
// only match the original text, while a secret split by an invisible
// character only matches after that character is gone. Shortening comes last.
func cleanDetail(text string, redact func(string) string) string {
	if strings.TrimSpace(text) == "" {
		return ""
	}
	line := []rune(detailNeutralizer.Replace(redact(singleLine(redact(text)))))
	if len(line) <= triggerDetailLimit {
		return string(line)
	}
	return strings.TrimRight(string(line[:triggerDetailLimit-1]), " ") + "…"
}

// singleLine drops invisible formatting characters and collapses control
// characters and every kind of whitespace to single spaces.
func singleLine(text string) string {
	visible := strings.Map(func(r rune) rune {
		switch {
		case unicode.Is(unicode.Cf, r):
			return -1
		case unicode.IsControl(r):
			return ' '
		}
		return r
	}, text)
	return strings.Join(strings.Fields(visible), " ")
}
