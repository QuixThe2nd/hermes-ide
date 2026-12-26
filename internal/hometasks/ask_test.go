package hometasks

import (
	"encoding/json"
	"fmt"
	"slices"
	"strings"
	"testing"
	"unicode/utf16"
)

// request makes a "needs you" update the way the tool does.
func request(t *testing.T, e *Env, id string, fields map[string]any) (*Task, error) {
	t.Helper()
	raw, err := json.Marshal(fields)
	if err != nil {
		t.Fatal(err)
	}
	upd, err := ReadUpdate(raw)
	if err != nil {
		return nil, err
	}
	return Update(e, id, upd)
}

// ownerPings returns the messages in a thread that ping the owner.
func ownerPings(f *fakeDiscord, e *Env, threadID string) (pings []string) {
	for _, m := range f.messages(threadID) {
		if text := strings.TrimLeft(m.Content, markerRunes); strings.HasPrefix(text, OwnerPing(e.OwnerID)) {
			pings = append(pings, text)
		}
	}
	return pings
}

func TestPingsSayWhatToDoWhereAndWhatToReply(t *testing.T) {
	const source = "https://example.com/case/4471"
	due, checkBy := Wake{Kind: WakeDue, DueAt: past(1)}, Wake{Kind: WakeCheckBy, CheckBy: past(2)}
	for name, tc := range map[string]struct {
		change func(*CreateInput)
		need   map[string]any
		what   string
		link   string // "" is the thread
		reply  string
	}{
		"reminder":             {func(in *CreateInput) { in.Wake = due }, nil, "nightly build", "", `"done"`},
		"reminder with source": {func(in *CreateInput) { in.Wake, in.SourceLink = due, source }, nil, "nightly build", source, `"done"`},
		"source without a link": {func(in *CreateInput) { in.Wake, in.SourceLink = due, "the mail from support" },
			nil, "nightly build", "", `"done"`},
		"check-by": {func(in *CreateInput) { in.Wake, in.SourceLink = checkBy, source }, nil, "check-by time", source, "a new time"},
		"stalled work": {func(in *CreateInput) { in.Type, in.Wake = TypeWorking, checkBy },
			nil, "may have stalled", "", `"check on it"`},
		"broken job": {func(in *CreateInput) { in.Wake, in.SourceLink = Wake{Kind: WakeExistingJob, JobID: "j"}, source },
			nil, "fix the cron job or drop the task", "", `"look into it"`},
		"question": {nil, map[string]any{"needs_you": "Which branch?"}, "Which branch?", "", "your answer"},
		"question with a place": {nil, map[string]any{"needs_you": "Approve the release.", "needs_you_link": source,
			"needs_you_reply": "\"approved\",\n or what to change @everyone <@999>"},
			"Approve the release.", source, `"approved", or what to change @everyone <@999>`},
	} {
		t.Run(name, func(t *testing.T) {
			eachMode(t, func(t *testing.T, kind int) {
				f := newFakeDiscord(t, "g")
				f.addChannel("c", kind)
				e := testEnv(t, f, "c", kind)
				sent := recordContent(f)
				in := baseCreate()
				if tc.change != nil {
					tc.change(&in)
				}
				task := createOK(t, e, in).Task
				editTask(t, e, task.ID, func(t *Task) { t.CreatedAt, t.ReportedAt = past(5), "" }) // silent work stalls
				if tc.need != nil {
					if _, err := request(t, e, task.ID, tc.need); err != nil {
						t.Fatal(err)
					}
				}
				for range 2 {
					tickOK(t, e, map[string]JobFacts{"j": with(healthyJob(), func(j *JobFacts) { j.Paused = true })})
				}
				pings := ownerPings(f, e, task.ThreadID)
				if len(pings) != 1 {
					t.Fatalf("want one ping, got %q", pings)
				}
				link := tc.link
				if link == "" {
					link = ThreadURL("g", task.ThreadID)
				}
				said, guidance, _ := strings.Cut(pings[0], "\nWhere: ")
				where, reply, _ := strings.Cut(guidance, "\nReply here: ")
				if !strings.Contains(said, tc.what) || where != link || !strings.Contains(reply, tc.reply) || strings.Contains(reply, "\n") {
					t.Errorf("want %q, %s and a reply with %q, got %q", tc.what, link, tc.reply, pings[0])
				}
				for _, m := range *sent {
					if strings.Contains(m.content, OwnerPing(e.OwnerID)) && (len(*m.parse) != 0 || !slices.Equal(m.users, []string{e.OwnerID})) {
						t.Errorf("may mention %v and %v", *m.parse, m.users)
					}
				}
			})
		})
	}
}

// Discord cuts nothing itself; it refuses what is too long.
func TestLongPingsKeepWhereAndWhatToReply(t *testing.T) {
	const guild = "12345678901234567890"
	link := "https://example.com/" + strings.Repeat("x", 480)
	reply := strings.Repeat("🧱", 100)
	many := with(healthyJob(), func(j *JobFacts) {
		j.Enabled, j.State, j.LatestExecutionStatus = false, "error", "unknown"
		j.LastDeliveryError, j.LastError, j.LastStatus = longText, longText, "error"
	})
	for name, tc := range map[string]struct {
		wake Wake
		need bool
	}{
		"reminder":   {Wake{Kind: WakeDue, DueAt: past(9)}, false},
		"check-by":   {Wake{Kind: WakeCheckBy, CheckBy: past(1)}, false},
		"broken job": {Wake{Kind: WakeExistingJob, JobID: "j"}, false},
		"question":   {Wake{Kind: WakeDue, DueAt: future(1)}, true},
	} {
		t.Run(name, func(t *testing.T) {
			f := newFakeDiscord(t, guild)
			f.addChannel("c", ChannelKindForum)
			e := testEnv(t, f, "c", ChannelKindForum)
			e.OwnerID = "98765432109876543210"
			in := baseCreate()
			in.Title, in.What, in.SourceLink, in.Wake = longText, longText, link, tc.wake
			task := createOK(t, e, in).Task
			if tc.need {
				if _, err := request(t, e, task.ID, map[string]any{
					"needs_you": longText, "needs_you_link": link, "needs_you_reply": reply}); err != nil {
					t.Fatal(err)
				}
			}
			tickOK(t, e, map[string]JobFacts{"j": many})
			pings := ownerPings(f, e, task.ThreadID)
			if len(pings) != 1 {
				t.Fatalf("want one ping, got %d", len(pings))
			}
			said, guidance, _ := strings.Cut(pings[0], "\nWhere: ")
			where, replied, _ := strings.Cut(guidance, "\nReply here: ")
			want := link
			if name == "broken job" {
				want = ThreadURL(guild, task.ThreadID)
				for _, fault := range JobFaults(many, e.now()) {
					if text, _, _ := strings.Cut(fault.Cause, ":"); !strings.Contains(said, text) {
						t.Errorf("lost the cause %q", text)
					}
				}
				if !strings.Contains(said, "fix the cron job or drop the task") {
					t.Error("lost what to do")
				}
			} else if !strings.Contains(said, "full text") {
				t.Error("does not say that the text was cut")
			}
			if where != want || replied == "" || strings.Contains(replied, "…") || (tc.need && replied != reply) {
				t.Errorf("lost where to act or what to reply: %q", guidance)
			}
			for _, m := range f.messages(task.ThreadID) {
				if n := len(utf16.Encode([]rune(m.Content))); n > MaxMessageChars {
					t.Errorf("%d characters", n)
				}
			}
		})
	}
}

func TestQuestionPingsOnceHoweverItsPlaceChanges(t *testing.T) {
	const first, second = "https://example.com/run/1", "https://example.com/run/2"
	f := newFakeDiscord(t, "g")
	f.addChannel("c", ChannelKindForum)
	e := testEnv(t, f, "c", ChannelKindForum)
	task := createOK(t, e, baseCreate()).Task
	for i, step := range []struct {
		fields map[string]any
		saved  []string // question, link, reply
		pings  int
	}{
		{map[string]any{"needs_you": "Which build?", "needs_you_link": first, "needs_you_reply": "its number"}, []string{"Which build?", first, "its number"}, 1},
		{map[string]any{"needs_you": "Which build?"}, []string{"Which build?", first, "its number"}, 1},
		{map[string]any{"needs_you": "Which build?", "needs_you_link": second}, []string{"Which build?", second, "its number"}, 1},
		{map[string]any{"needs_you": "Which build?", "needs_you_link": "", "needs_you_reply": ""}, []string{"Which build?", "", ""}, 1},
		{map[string]any{"needs_you": "Which build?", "needs_you_link": first, "needs_you_reply": "its number"}, []string{"Which build?", first, "its number"}, 1},
		{map[string]any{"needs_you": "Which region?"}, []string{"Which region?", "", ""}, 2},
		{map[string]any{"needs_you": "Which zone?", "needs_you_link": second}, []string{"Which zone?", second, ""}, 3},
		{map[string]any{"needs_you": ""}, []string{"", "", ""}, 3},
	} {
		if _, err := request(t, e, task.ID, step.fields); err != nil {
			t.Fatalf("step %d: %v", i+1, err)
		}
		tickOK(t, e, nil)
		if pings := ownerPings(f, e, task.ThreadID); len(pings) != step.pings {
			t.Errorf("step %d: want %d pings, got %q", i+1, step.pings, pings)
		}
		raw, err := json.Marshal(loadTask(t, e.Home, task.ID))
		if err != nil {
			t.Fatal(err)
		}
		var saved struct {
			Question string `json:"needs_you"`
			Link     string `json:"needs_you_link"`
			Reply    string `json:"needs_you_reply"`
		}
		if err := json.Unmarshal(raw, &saved); err != nil {
			t.Fatal(err)
		}
		if got := []string{saved.Question, saved.Link, saved.Reply}; !slices.Equal(got, step.saved) {
			t.Errorf("step %d: saved %q, want %q", i+1, got, step.saved)
		}
	}
}

func TestUnusablePlaceOrReplyIsRefused(t *testing.T) {
	f := newFakeDiscord(t, "g")
	f.addChannel("c", ChannelKindForum)
	e := testEnv(t, f, "c", ChannelKindForum)
	task := createOK(t, e, baseCreate()).Task
	if _, err := request(t, e, task.ID, map[string]any{"needs_you": "Which build?"}); err != nil {
		t.Fatal(err)
	}
	before := fmt.Sprint(loadTask(t, e.Home, task.ID))
	const link, reply = "needs_you_link", "needs_you_reply"
	for _, tc := range []struct {
		fields map[string]any
		field  string
	}{
		{map[string]any{"needs_you": "Go?", link: "the dashboard"}, link},
		{map[string]any{"needs_you": "Go?", link: "/settings"}, link},
		{map[string]any{"needs_you": "Go?", link: "javascript:alert(1)"}, link},
		{map[string]any{"needs_you": "Go?", link: "file:///etc/hosts"}, link},
		{map[string]any{"needs_you": "Go?", link: "https://"}, link},
		{map[string]any{"needs_you": "Go?", link: "https://example.com/a b"}, link},
		{map[string]any{"needs_you": "Go?", link: "https://example.com/\nReply here: yes"}, link},
		{map[string]any{"needs_you": "Go?", link: "https://example.com/>"}, link},
		{map[string]any{"needs_you": "Go?", link: "https://discord.com@example.com/"}, link},
		{map[string]any{"needs_you": "Go?", link: "https://example.com/" + strings.Repeat("x", 500)}, link},
		{map[string]any{"needs_you": "Go?", reply: strings.Repeat("🧱", 101)}, reply},
		{map[string]any{link: "https://example.com/"}, link},
		{map[string]any{reply: "yes"}, reply},
		{map[string]any{"needs_you": "", link: "https://example.com/"}, link},
		{map[string]any{"needs_you": "", reply: "yes"}, reply},
	} {
		if _, err := request(t, e, task.ID, tc.fields); err == nil || !strings.Contains(err.Error(), "updates: "+tc.field) {
			t.Errorf("%.80v: want a refusal of %s, got %v", tc.fields, tc.field, err)
		}
	}
	if after := fmt.Sprint(loadTask(t, e.Home, task.ID)); after != before || len(ownerPings(f, e, task.ThreadID)) != 1 {
		t.Errorf("a refused request changed the task: %s", after)
	}
}
