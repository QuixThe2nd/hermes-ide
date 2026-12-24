package hometasks

import (
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"strings"
)

// ThreadNameMax is Discord's thread-name limit.
const ThreadNameMax = 100

// DiscordNonceMaxChars is Discord's documented nonce limit (Create Message:
// nonce "up to 25 characters"). A longer nonce is rejected with a 400, which
// would surface as a task fault on every posting path.
const DiscordNonceMaxChars = 25

// MaxMessageChars is Discord's content limit for one message.
const MaxMessageChars = 2000

// clipNotice tails a clipped message: the full text always lives in the
// task record (the store is the truth; Discord only displays it).
const clipNotice = "\n… (full text in the task record)"

// ClipMessage bounds a message body to Discord's content limit, rune-safely.
// Applied at the client boundary so every posting path is covered; the
// unclipped text stays in the task record.
func ClipMessage(s string) string {
	return truncate(s, MaxMessageChars, clipNotice)
}

// Count UTF-16 units conservatively: non-BMP characters take two.
func truncate(s string, limit int, suffix string) string {
	units := 0
	cut := 0
	keep := limit - len([]rune(suffix))
	for i, r := range s {
		if units <= keep {
			cut = i
		}
		units++
		if r > 0xffff {
			units++
		}
		if units > limit {
			// The last "<" kept may open a time that ends past the cut.
			if open := strings.LastIndexByte(s[:cut], '<'); open >= 0 && open+len(timeMarkup.FindString(s[open:])) > cut {
				cut = open
			}
			return strings.TrimSpace(s[:cut]) + suffix
		}
	}
	return s
}

// maxTitle and maxCauses keep a message's state and causes from being clipped
// off: together with the other text around them they fit into one message.
const (
	maxTitle  = 200
	maxCauses = 1200
)

func (t *Task) shortTitle() string { return truncate(t.Title, maxTitle, "…") }

// causesText names every cause, whatever the length of the errors they quote.
func causesText(faults []Fault) string {
	causes := make([]string, len(faults))
	for i, fault := range faults {
		causes[i] = truncate(fault.Cause, maxCauses/len(faults)-len("; "), "…")
	}
	return strings.Join(causes, "; ")
}

// ThreadName builds the short plain-English title including the state, e.g.
// "Uber refund · waiting". Discord strictly rate-limits renames, so callers
// set this at creation and on explicit title edits only — never per state
// change (forum tags / the starter message carry live state instead).
func ThreadName(t *Task) string {
	label := StateLabel(t)
	room := ThreadNameMax - len([]rune(label)) - 3 // " · "
	title := truncate(t.Title, room, "…")
	return fmt.Sprintf("%s · %s", title, label)
}

// TaskIDMarker is the ownership proof embedded in every first post. Thread
// adoption scans for it so two tasks that happen to share a title never get
// folded into one thread.
func TaskIDMarker(taskID string) string {
	return "Task ID: `" + taskID + "`"
}

// FirstPost is the body of the thread's first message: what is tracked, when
// the user will hear back, and when it stops.
func FirstPost(t *Task) string { return opening(t, shownTime) }

// opening is the first post with its times written by at. It doubles as the
// seeded opening of the thread's session, so it carries the task ID — an agent
// answering a reply in the thread learns which task the thread is for.
// What must survive clipping comes before the task's own text.
func opening(t *Task, at func(stored string) string) string {
	var b strings.Builder
	fmt.Fprintln(&b, TaskIDMarker(t.ID))
	if cause := shownFault(t); cause != "" {
		fmt.Fprintf(&b, "Broken: %s\n", cause)
	}
	fmt.Fprintf(&b, "**%s** — %s\n", t.shortTitle(), StateLabel(t))
	b.WriteString(workLines(t, at))
	if t.Wake.PromptEdited && t.Open() && t.PendingClose == "" {
		b.WriteString("Its cron job's prompt may have been edited by hand, so the job does not follow changes to this task.\n")
	}
	fmt.Fprintf(&b, "Tracking: %s\n", t.What)
	fmt.Fprintf(&b, "You'll hear back: %s\n", t.HearBack)
	fmt.Fprintf(&b, "This stops when: %s\n", t.StopCondition)
	if t.SourceLink != "" {
		fmt.Fprintf(&b, "Source: %s\n", t.SourceLink)
	}
	b.WriteString("\nReplies in this thread are about this task; use the `track_task` tool with this ID to update, finish, or drop it.")
	return b.String()
}

// shownFault is the fault a display names. A closed or closing task has none.
func shownFault(t *Task) string {
	if !t.Open() || t.PendingClose != "" {
		return ""
	}
	return truncate(t.FaultCause, maxCauses, "…") // an older build may have saved a longer one
}

// StarterMessage is the text-mode channel message a task thread hangs off.
// It shows the live state (edited on state changes — thread renames are
// rate-limited, message edits are not).
func StarterMessage(t *Task) string {
	if cause := shownFault(t); cause != "" {
		return fmt.Sprintf("Broken: %s\n**%s** — %s", cause, t.shortTitle(), t.What)
	}
	state := StateLabel(t)
	if work := workLines(t, shownTime); work != "" {
		state += "\n" + strings.TrimSpace(work)
	} else if t.Open() && t.PendingClose == "" {
		state += " · " + wakeSummary(t)
	}
	return fmt.Sprintf("**%s** — %s\n%s", t.shortTitle(), state, t.What)
}

func wakeSummary(t *Task) string {
	switch t.Wake.Kind {
	case WakeDue:
		if t.Wake.RepeatEverySeconds > 0 {
			return fmt.Sprintf("reminder due %s, repeating", shownTime(t.Wake.DueAt))
		}
		return fmt.Sprintf("reminder due %s", shownTime(t.Wake.DueAt))
	case WakeJob, WakeExistingJob:
		return fmt.Sprintf("watching cron job `%s`", t.Wake.JobID)
	case WakeCheckBy:
		return fmt.Sprintf("check by %s", shownTime(t.Wake.CheckBy))
	}
	return ""
}

// ReminderMessage is the due-reminder post, pinging the owner. Late marks
// reminders posted after downtime so the user knows the instant passed.
func ReminderMessage(t *Task, instance string, late bool) string {
	var b strings.Builder
	b.WriteString(OwnerPing(t.OwnerID))
	fmt.Fprintf(&b, "⏰ **Reminder: %s**\n", t.shortTitle())
	if late {
		fmt.Fprintf(&b, "(was due %s — posted late after downtime)\n", shownTime(instance))
	}
	b.WriteString(t.What)
	b.WriteString("\nReply here when done, or ask to drop it.")
	return b.String()
}

// FaultMessage is the broken-task ping, posted once per distinct fault.
func FaultMessage(t *Task, cause string) string {
	return fmt.Sprintf("%s⚠️ **%s** is broken: %s.\nI'll keep watching it; fix the cron job or drop the task.",
		OwnerPing(t.OwnerID), t.shortTitle(), cause)
}

// NeedsYouMessage is the check-by ping, posted once.
func NeedsYouMessage(t *Task) string {
	return fmt.Sprintf("%s🔔 **%s** needs you: its check-by time (%s) passed.\n%s",
		OwnerPing(t.OwnerID), t.shortTitle(), shownTime(t.Wake.CheckBy), t.What)
}

// FinishMessage posts the result with an owner ping before the thread closes.
func FinishMessage(t *Task, result string) string {
	return fmt.Sprintf("%s✅ **%s** — done.\n%s", OwnerPing(t.OwnerID), t.shortTitle(), result)
}

// DropMessage closes quietly: a note for thread readers, no owner ping.
func DropMessage(t *Task) string {
	return fmt.Sprintf("🗑️ **%s** — dropped without a result.", t.shortTitle())
}

// OwnerPing renders the owner mention. Delivery waits for a known owner.
func OwnerPing(ownerID string) string {
	if ownerID == "" {
		return ""
	}
	return "<@" + ownerID + "> "
}

// ThreadURL links a thread back from the chat the task was created in.
func ThreadURL(guildID, threadID string) string {
	return fmt.Sprintf("https://discord.com/channels/%s/%s", guildID, threadID)
}

// JobPrompt is the prompt of a cron job this feature creates for a task.
// It carries the task ID, tells the run to call track_task finish when the
// stop condition is met, and to stay silent when nothing changed ([SILENT]
// is the scheduler's delivery-suppression marker).
func JobPrompt(t *Task, threadURL, instructions string) string {
	return fmt.Sprintf(`You are the watcher for tracked task %s ("%s").

What is being tracked: %s
Stop condition: %s
What the user hears back: %s
Watcher instructions: %s

Rules for this run:
- Check on the task. If nothing changed, reply with exactly [SILENT] and nothing else.
- If the stop condition is met, call the track_task tool with action="finish", task_id=%q, and a result summarising the outcome. That posts the result, pings the owner, and closes the tracking thread.
- After a successful finish, reply with exactly [SILENT] so the scheduler does not deliver the result twice.
- If you need input, call track_task with action="update", task_id=%q, updates={"needs_you": "your specific question"}. This pings the owner in the thread and keeps the watcher running. Reuse the same wording until the need changes. Once answered, clear it with the same update and updates={"needs_you": ""}. After either successful update reply exactly [SILENT].
- The task's Discord thread is %s — updates about this task belong there (track_task handles that); do not post about it anywhere else.`,
		t.ID, t.Title, t.What, t.StopCondition, t.HearBack, instructions, t.ID, t.ID, threadURL)
}

// ActionNonce is the deterministic Discord nonce for one (task, action)
// pair. Crash-after-send and cross-process retries reuse it; with
// enforce_nonce Discord dedupes for a few minutes. After that recovery
// requires our marked post to still appear in recent message history.
func ActionNonce(taskID, claimKey string) string {
	sum := sha256.Sum256([]byte("hometasks:" + taskID + ":" + claimKey))
	// 24 hex chars: inside Discord's documented 25-char nonce limit.
	return hex.EncodeToString(sum[:12])
}

// markerRunes are zero-width, and each takes three bytes in UTF-8.
const markerRunes = "\u200b\u200c\u200d\u2060"

const markerBytes = 48 * 3

// Encode a fixed-width delivery ID in zero-width characters. Prefix it so
// clipping a long body never drops the marker or changes the visible text.
func deliveryMarker(nonce string) string {
	sum := sha256.Sum256([]byte(nonce))
	var b strings.Builder
	for _, v := range sum[:12] {
		for shift := 6; shift >= 0; shift -= 2 {
			at := int((v>>shift)&3) * 3
			b.WriteString(markerRunes[at : at+3])
		}
	}
	return b.String()
}

// markedContent clips content behind the markers of the actions it delivers.
func markedContent(content string, nonces []string) string {
	var markers strings.Builder
	for _, nonce := range nonces {
		markers.WriteString(deliveryMarker(nonce))
	}
	return markers.String() + truncate(content, MaxMessageChars-markers.Len()/3, clipNotice)
}

// leadingMarkers returns the delivery markers a message starts with.
func leadingMarkers(content string) (markers []string) {
	for len(content) >= markerBytes && strings.Trim(content[:markerBytes], markerRunes) == "" {
		markers = append(markers, content[:markerBytes])
		content = content[markerBytes:]
	}
	return markers
}
