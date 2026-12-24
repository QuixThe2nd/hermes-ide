package hometasks

import (
	"encoding/json"
	"net/http"
	"slices"
	"strings"
	"testing"
)

type sentContent struct {
	route, content string
	parse          *[]string
	users          []string
}

// recordContent captures every request that sends message content, including
// the opening message nested inside a forum thread create.
func recordContent(f *fakeDiscord) *[]sentContent {
	var sent []sentContent
	f.Before = func(_ http.ResponseWriter, method, path string, raw []byte) bool {
		type message struct {
			Content  *string `json:"content"`
			Mentions struct {
				Parse *[]string `json:"parse"`
				Users []string  `json:"users"`
			} `json:"allowed_mentions"`
		}
		var body struct {
			message
			Message message `json:"message"`
		}
		_ = json.Unmarshal(raw, &body)
		for _, m := range []message{body.message, body.Message} {
			if m.Content != nil {
				sent = append(sent, sentContent{method + " " + path, *m.Content, m.Mentions.Parse, m.Mentions.Users})
			}
		}
		return false
	}
	return &sent
}

// Titles, instructions and cron errors are untrusted text. Only the mention
// we write ourselves may notify anyone.
func TestOnlyIntendedOwnerIsMentioned(t *testing.T) {
	const hostile = "@everyone @here <@&77> <@999> <@owner-1>"
	for _, kind := range []int{ChannelKindForum, ChannelKindText} {
		f := newFakeDiscord(t, "g")
		f.addChannel("c", kind)
		e := testEnv(t, f, "c", kind)
		sent := recordContent(f)

		in := baseCreate()
		in.Title, in.What, in.HearBack, in.StopCondition = hostile, hostile, hostile, hostile
		in.Wake = Wake{Kind: WakeDue, DueAt: past(1)}
		reminder := createOK(t, e, in).Task
		in.Wake = Wake{Kind: WakeCheckBy, CheckBy: past(1)}
		checkpoint := createOK(t, e, in).Task
		in.Wake = Wake{Kind: WakeExistingJob, JobID: "j"}
		watcher := createOK(t, e, in).Task
		tickOK(t, e, map[string]JobFacts{"j": {Exists: true, Enabled: true, LastDeliveryError: hostile}})
		need, what := hostile, hostile+" again"
		if _, err := Update(e, reminder.ID, UpdateInput{NeedsYou: &need, What: &what}); err != nil {
			t.Fatal(err)
		}
		if _, err := Finish(e, reminder.ID, hostile); err != nil {
			t.Fatal(err)
		}
		if _, err := Drop(e, checkpoint.ID, hostile); err != nil {
			t.Fatal(err)
		}

		pings := map[string]int{}
		for _, m := range *sent {
			var want []string
			if strings.HasPrefix(strings.TrimLeft(m.content, "\u200b\u200c\u200d\u2060"), OwnerPing(e.OwnerID)) {
				want = []string{e.OwnerID}
				pings[m.route]++
			}
			if m.parse == nil || len(*m.parse) != 0 || !slices.Equal(m.users, want) {
				t.Errorf("kind %d: %s may mention parse=%v users=%v, want only %v\n%.80q", kind, m.route, m.parse, m.users, want, m.content)
			}
		}
		for id, want := range map[string]int{reminder.ThreadID: 3, checkpoint.ThreadID: 1, watcher.ThreadID: 1} {
			if got := pings["POST /channels/"+id+"/messages"]; got != want {
				t.Errorf("kind %d: thread %s got %d owner pings, want %d", kind, id, got, want)
			}
		}
	}
}
