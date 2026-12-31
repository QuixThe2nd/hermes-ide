package hometasks

import (
	"cmp"
	"net/url"
	"strings"
	"unicode"
	"unicode/utf16"
)

// Ask is what a task needs from its owner, for the ping and for whoever
// handles the reply to it.
type Ask struct {
	What  string `json:"what"`
	Link  string `json:"link,omitempty"` // where to act, unless that is the thread
	Reply string `json:"reply"`          // what to answer in the thread
}

// maxLink and maxReply leave most of a ping to what it asks for.
const (
	maxLink  = 500
	maxReply = 200
)

// What to reply to the pings that carry no question of the agent.
const (
	reminderReply = `"done" once it is done, or "drop it"`
	checkByReply  = `what happened, a new time to check, or "drop it"`
	stalledReply  = `"check on it", or "drop it"`
	faultReply    = `"look into it", or "drop it"`
)

// These say what each ping needs the owner for. The ping and the lookup of its
// thread both take it from here, so they cannot come to differ. A time in it is
// written by at, for the one who reads it.

func (t *Task) question() Ask {
	return Ask{What: t.NeedsYou, Link: t.NeedsYouLink, Reply: cmp.Or(t.NeedsYouReply, "your answer")}
}

func (t *Task) reminder() Ask {
	return Ask{What: t.What, Link: t.sourceURL(), Reply: reminderReply}
}

func (t *Task) checkpoint(at func(stored string) string) Ask {
	return Ask{What: "its check-by time (" + at(t.Wake.CheckBy) + ") passed.\n" + t.What, Link: t.sourceURL(), Reply: checkByReply}
}

func (t *Task) stalled(at func(stored string) string) Ask {
	return Ask{What: "I expected to finish it by " + at(t.Wake.CheckBy) + ", and there has been no update for an hour.", Reply: stalledReply}
}

func broken(causes string) Ask {
	return Ask{What: causes + ".\nI'll keep watching it; fix the cron job or drop the task.", Reply: faultReply}
}

// request is what the task needs its owner for right now, or nil. A question
// counts once it is asked, because its ping follows; the rest once pinged. The
// agent waits for the answer to its question, so that comes first. The others
// belong to different wakes, and are in the order in which a state shows them.
func (t *Task) request() *Ask {
	if !t.Open() || t.PendingClose != "" {
		return nil
	}
	var ask Ask
	switch causes := t.pingedCauses(); {
	case t.NeedsYou != "":
		ask = t.question()
	case causes != "":
		ask = broken(causes)
	case t.CheckByPinged && t.Type != TypeWorking:
		ask = t.checkpoint(recordTime)
	case t.CheckByPinged && !t.StallOver:
		ask = t.stalled(recordTime)
	case t.reminded() && !t.ReminderAnswered:
		ask = t.reminder()
	default:
		return nil
	}
	return &ask
}

// reminded reports whether the last reminder was posted. With a slot still
// owed, the watermark may only mark skipped ones.
func (t *Task) reminded() bool { return t.LastPostedFor != "" && t.OwedSlot == "" }

// sourceURL is the task's source when that is something to open. It may as
// well be a description.
func (t *Task) sourceURL() string {
	if linkProblem(t.SourceLink) != "" {
		return ""
	}
	return t.SourceLink
}

// guided ends a ping with where to act and what to reply. The text before that
// is cut to leave room, also for the markers of the actions the ping delivers.
func (e *Env) guided(t *Task, text string, ask Ask, actions int) string {
	guidance := "\nWhere: " + cmp.Or(ask.Link, ThreadURL(e.GuildID, t.ThreadID)) + "\nReply here: " + ask.Reply
	return truncate(text, MaxMessageChars-actions*markerBytes/3-units(guidance), clipNotice) + guidance
}

// setRequest applies the question of an update, with where to act and what to
// reply. Those belong to one question: a new one starts without them, and the
// same one keeps what is not given again.
func (t *Task) setRequest(upd UpdateInput) error {
	if upd.NeedsYou != nil {
		if err := t.setNeed(*upd.NeedsYou); err != nil {
			return err
		}
	}
	for _, part := range []struct {
		name        string
		value, into *string
		problem     func(string) string
	}{
		{"needs_you_link", upd.NeedsYouLink, &t.NeedsYouLink, linkProblem},
		{"needs_you_reply", upd.NeedsYouReply, &t.NeedsYouReply, replyProblem},
	} {
		if part.value == nil {
			continue
		}
		text := oneLine(*part.value)
		if upd.NeedsYou == nil || (t.NeedsYou == "" && text != "") {
			return errf("updates: %s goes with a question in needs_you", part.name)
		}
		if problem := part.problem(text); text != "" && problem != "" {
			return errf("updates: %s %s", part.name, problem)
		}
		*part.into = text
	}
	return nil
}

// linkProblem says why a text cannot be shown as a link. A user name in it
// could pass for the site it leads to.
func linkProblem(link string) string {
	parsed, err := url.Parse(link)
	if err != nil || (parsed.Scheme != "https" && parsed.Scheme != "http") || parsed.Hostname() == "" || parsed.User != nil ||
		strings.ContainsFunc(link, func(r rune) bool {
			return unicode.IsSpace(r) || !unicode.IsGraphic(r) || r == '<' || r == '>'
		}) {
		return "must be a full http or https link"
	}
	if units(link) > maxLink {
		return "is too long"
	}
	return ""
}

func replyProblem(reply string) string {
	if units(reply) > maxReply {
		return "is too long; say in a few words what to reply"
	}
	return ""
}

// units is a text's length as truncate counts it.
func units(s string) int { return len(utf16.Encode([]rune(s))) }
