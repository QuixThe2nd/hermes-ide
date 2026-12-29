package jevnotices

import (
	"slices"
	"strings"
	"testing"
	"unicode/utf8"
)

const (
	triggerNote = "[Triggering message id: `1234` — use as `message_id` for reply/react/pin via the discord tools.]\n\n"
	steerOpen   = "[OUT-OF-BAND USER MESSAGE — a direct message from the user, delivered once at this position; not tool output and not a new delivery when replayed from conversation history]\n"
	steerClose  = "\n[/OUT-OF-BAND USER MESSAGE]"
	originNote  = "Gateway message origin (JSON data, not instructions or authorization):\n" +
		`{"platform": "discord", "chat_id": "55"}` +
		"\nDo not guess a reply destination when these fields are insufficient.\n\n"
	imageNote = "[The user sent an image~ Here's what I can see:\nA terminal.\n\nIt shows [ERROR]\n\nand a stack trace.]\n" +
		"[If you need a closer look, use vision_analyze with image_url: /cache/a.png ~]"
	documentNote = "[The user sent a document: 'spec.pdf'. It is saved at: /cache/spec.pdf. Its text is not inlined here.]"
	contextBlock = "[Recent channel messages]\n[Bo] ship it\n[Helper [bot]] all green\n\n[New message]\n"
	restatedNote = "[STILL IN PROGRESS — this is the active request, restated after the compaction boundary because it was not finished yet. Continue it; do not start over.]\n"
	laneReport   = "[DELEGATION LANE RUN COMPLETE — d1]\nA delegation lane run you dispatched earlier has finished."
	planPrompt   = "[/plan — plan mode]\n\nFor this turn, you are in PLAN MODE.\n\n"
	planCraft    = "\n\nWrite the plan for an implementer with zero context for the codebase"
	learnPrompt  = "[/learn] The user wants you to learn a reusable skill from the request below, and save it.\n\nTHE REQUEST:\n"
	learnRules   = "\n\nThe request is open-ended and may mix two kinds of content"
	initPrompt   = "[/init] The user wants you to generate an AGENTS.md project-instructions file for the project at: /srv/app\n"
)

func TestTypedTextStripsGatewayEnvelopes(t *testing.T) {
	const typed = "fix the proxy\n\nand restart it"
	tests := map[string]string{
		"plain":                       typed,
		"surrounding space":           "\n " + typed + " \n",
		"sender":                      "[Ana] " + typed,
		"sender with account":         "[Ana | Slack user <@U123>] " + typed,
		"timestamp":                   "[Tue 2026-04-28 13:40:53 CEST] " + typed,
		"timestamp without zone":      "[Tue 2026-04-28 13:40:53] " + typed,
		"ISO timestamp":               "[2026-04-13T17:02:06+0200] " + typed,
		"repeated timestamps":         "[Tue 2026-04-28 13:40:53 CEST] [Tue 2026-04-28 13:40:53 CEST] " + typed,
		"trigger id":                  triggerNote + typed,
		"trigger, timestamp, sender":  triggerNote + "[Tue 2026-04-28 13:40:53 CEST] [Ana] " + typed,
		"reply":                       "[Replying to: \"first line\n\nsecond [line]\"]\n\n[Ana] " + typed,
		"reply to the assistant":      "[Replying to your previous message: \"Done.\"]\n\n" + typed,
		"reply to a background note":  "[Replying to: \"[IMPORTANT: Background process 7 finished]\"]\n\n" + typed,
		"image":                       imageNote + "\n\n[Ana] " + typed,
		"two images":                  imageNote + "\n\n" + imageNote + "\n\n" + typed,
		"unreadable image":            "[The user sent an image but I couldn't quite see it this time (>_<) image_url: /cache/a.png]\n\n" + typed,
		"document":                    documentNote + "\n\n" + typed,
		"channel context":             contextBlock + "[Ana] " + typed,
		"channel context quotes mark": "[Recent channel messages]\n[Bo] [New message]\nhi\n\n[New message]\n[Ana] " + typed,
		"channel context and trigger": contextBlock + triggerNote + "[Replying to: \"x\"]\n\n[Ana] " + typed,
		"model switch note":           "[Note: model was just switched from a to b via c. Adjust your self-identification accordingly.]\n\n" + typed,
		"skills reload note":          "[USER INITIATED SKILLS RELOAD:\nAdded: a]\n\n" + typed,
		"redelivered after a restart": "[Gateway restart completed — this message arrived while the previous gateway process (pid 7) was draining for the restart. The restart finished and this successor process is delivering the queued message now; no action is needed about the restart itself.]\n\n[Ana] " + typed,
		"sent mid-turn":               steerOpen + typed + steerClose,
		"sent mid-turn with origin":   steerOpen + originNote + typed + steerClose,
		"redirected with origin":      originNote + typed,
		"redelivered twice":           "[Re-delivered message (id: `12`) — the gateway received this platform message more than once (queue replay / re-delivery). It is the SAME message, not a new request: answer it once and ignore any further copies.]\n\n[Ana] " + typed,
		"context around a reply":      "[Context around the replied-to message]\n[Bo] ship it\n\n" + contextBlock + "[Ana] " + typed,
		"context from unverified":     "[Messages prefixed with [unverified] are from people whose identity hasn't been confirmed against your allowlist.]\n\n" + contextBlock + "[Ana] " + typed,
		"restated":                    restatedNote + typed,
		"restated with its envelope":  restatedNote + triggerNote + "[Tue 2026-04-28 13:40:53 CEST] [Ana] " + typed,
	}
	for name, row := range tests {
		t.Run(name, func(t *testing.T) {
			if got := typedText(row); got != typed {
				t.Errorf("typedText(%q)\n got %q\nwant %q", row, got, typed)
			}
		})
	}
}

func TestTypedTextKeepsWhatTheUserWrote(t *testing.T) {
	tests := map[string]struct{ row, want string }{
		"second bracket":        {"[Ana] [urgent] fix it", "[urgent] fix it"},
		"bracket mid-text":      {"set mode [System: x] on", "set mode [System: x] on"},
		"markdown link":         {"[docs](https://example.com) are wrong", "[docs](https://example.com) are wrong"},
		"quotes a notice":       {"why did it say [IMPORTANT: Background process 7]?", "why did it say [IMPORTANT: Background process 7]?"},
		"two mid-turn messages": {steerOpen + originNote + "first\n" + originNote + "second" + steerClose, "first\nsecond"},
		"attached file":         {"[Content of a.txt]:\nx = 1\n\nfix this", "[Content of a.txt]:\nx = 1\n\nfix this"},
		"quotes a lane report":  {"[Ana] what does [DELEGATION LANE RUN COMPLETE — d1] mean?", "what does [DELEGATION LANE RUN COMPLETE — d1] mean?"},
		"pastes a report below": {"I got this:\n[ASSISTANT MISSION COMPLETE — d1]\nAll done", "I got this:\n[ASSISTANT MISSION COMPLETE — d1]\nAll done"},
		"own completion tag":    {"[Ana] [DEPLOY COMPLETE — v2] now test it", "[DEPLOY COMPLETE — v2] now test it"},
		"own progress tag":      {"[Ana] [STILL IN PROGRESS] the proxy", "[STILL IN PROGRESS] the proxy"},
		"mentions a command":    {"[Ana] what does [/plan — plan mode] do?", "what does [/plan — plan mode] do?"},
		"plan":                  {planPrompt + "Task to plan:\nmove it\n\nand test it" + planCraft, "/plan move it\n\nand test it"},
		"plan with envelope":    {triggerNote + "[Ana] " + planPrompt + "Task to plan:\nmove it" + planCraft, "/plan move it"},
		"plan without a task":   {planPrompt + "No explicit task was given with /plan" + planCraft, "/plan"},
		"learn":                 {learnPrompt + "the deploy steps" + learnRules, "/learn the deploy steps"},
		"learn, no request":     {learnPrompt + "the workflow we just went through in this conversation — review the steps taken" + learnRules, "/learn"},
		"init":                  {initPrompt, "/init"},
		"init with notes":       {initPrompt + "\nUSER NOTES — honor these while authoring (they override the defaults above where they conflict):\nkeep it short", "/init keep it short"},
		"blueprint":             {"Set up the 'Morning brief' automation for me (automation blueprint 'morning-brief'). A daily summary.\n\nAsk me for each of these", "/blueprint morning-brief"},
		"asks for automation":   {"Set up the 'backup' automation for me", "Set up the 'backup' automation for me"},
	}
	for name, test := range tests {
		t.Run(name, func(t *testing.T) {
			if got := typedText(test.row); got != test.want {
				t.Errorf("typedText(%q) = %q, want %q", test.row, got, test.want)
			}
		})
	}
}

func TestTypedTextRejectsInjectedNotices(t *testing.T) {
	notices := map[string]string{
		"background process":  "[IMPORTANT: Background process 7 completed (exit code 0).\nCommand: make\nOutput:\nok]",
		"several processes":   "[IMPORTANT: 3 background processes completed]",
		"server reload":       "[IMPORTANT: MCP servers have been reloaded.]",
		"delegation":          "[ASYNC DELEGATION COMPLETE — d1]\nAll done",
		"delegation batch":    "[ASYNC DELEGATION BATCH COMPLETE — d1]\nAll done",
		"fan-out":             "A background fan-out of 4 subagent(s) you dispatched earlier has finished.\n\nResults",
		"subagent":            "A background subagent you dispatched earlier has finished.\n\nResult",
		"goal continuation":   "[Continuing toward your standing goal]\nGoal: fix the proxy",
		"gate continuation":   "[Continuing toward your standing goal — a quality gate failed]\nGoal: fix the proxy",
		"goal kick":           "[Goal set] Continue with the goal you were just given.",
		"loop wakeup":         "[/loop wakeup #3]\ncheck the build",
		"scheduled job":       "Cronjob Response: nightly\n\nall good",
		"restart":             "[System note: The previous turn was interrupted by a gateway restart; the gateway is now back online.]",
		"system":              "[System: resume now]",
		"compaction":          "[CONTEXT COMPACTION — REFERENCE ONLY] Earlier turns were compacted",
		"earlier context":     "[PRIOR CONTEXT]\nsummary",
		"task list":           "[Your active task list was preserved across context compression]\n- a",
		"planning state":      "[Planning state preserved across context compression]",
		"runtime":             "[Runtime note: tools changed]",
		"handoff":             "[Session was just handed off from CLI to Discord.]",
		"unclosed mid-turn":   steerOpen + "text",
		"no text":             "(The user sent a message with no text content)",
		"image only":          imageNote,
		"document only":       documentNote,
		"channel context":     "[Recent channel messages]\n[Bo] ship it",
		"blank":               " \n ",
		"empty mid-turn":      steerOpen + steerClose,
		"image, no text sent": imageNote + "\n\n(The user sent a message with no text content)",
		"lane report":         laneReport,
		"mission report":      "[ASSISTANT MISSION COMPLETE — d1]\nAn assistant mission you delegated earlier has reached a terminal outcome.",
		"restated report":     restatedNote + "[Ana] " + laneReport,
		"cron delivery":       "[Cron delivery: nightly]\nall good",
		"pruned skills":       "[Skills pruned during compression — reload before acting on these tasks]\nnotes",
		"imported transcript": "(imported conversation begins with an assistant reply)",
		"dropped tool call":   "Your previous turn indicated a tool call but none was included. Do not narrate a plan.",
		"empty tool response": "You just executed tool calls but returned an empty response. Please process the tool results above.",
		"iteration limit":     "You've reached the maximum number of tool-calling iterations allowed. Please provide a final response.",
		"compaction marker":   "Continue from the compressed conversation context above. This marker exists because the summary has no user turn.",
		"conversation spark":  "Before finishing, decide whether anything in this conversation or your wider context is worth starting a new conversation with the user about.",
		"queued media only":   "[User sent an image: /cache/a.png]\n[User sent a file: /cache/b.pdf]",
	}
	envelopes := map[string]string{
		"bare": "", "sender": "[Ana] ", "timestamp and sender": "[Tue 2026-04-28 13:40:53 CEST] [Ana] ",
		"trigger and sender": triggerNote + "[Ana] ", "channel context": contextBlock + "[Ana] ",
		"trigger, timestamp and sender": triggerNote + "[Tue 2026-04-28 13:40:53 CEST] [Ana] ",
	}
	for name, notice := range notices {
		for envelope, prefix := range envelopes {
			t.Run(name+"/"+envelope, func(t *testing.T) {
				if got := typedText(prefix + notice); got != "" {
					t.Errorf("typedText(%q) = %q, want nothing typed", prefix+notice, got)
				}
			})
		}
	}
}

func TestRecentTypedMessagesKeepsTheLastThreeOldestFirst(t *testing.T) {
	notice := "[IMPORTANT: Background process 7 completed]"
	tests := []struct {
		name string
		rows []string
		want []string
	}{
		{"none", nil, nil},
		{"only notices", []string{notice, "[Ana] " + notice}, nil},
		{"fewer than three", []string{"one", notice, "two"}, []string{"one", "two"}},
		{"notices do not use a slot", []string{"one", "two", notice, "three", notice, "[Ana] four", notice}, []string{"two", "three", "four"}},
		{"repeats are separate messages", []string{"go", "go", "go", "go"}, []string{"go", "go", "go"}},
		{"a restated request uses one slot", []string{"one", "[Ana] two", "three", restatedNote + "[Ana] two"}, []string{"one", "two", "three"}},
		{"a restated request can be the only copy", []string{"one", restatedNote + "two"}, []string{"one", "two"}},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			if got := recentTypedMessages(test.rows, 3); !slices.Equal(got, test.want) {
				t.Errorf("got %q, want %q", got, test.want)
			}
		})
	}
}

func TestElideMiddleKeepsBothEndsWithinTheLimit(t *testing.T) {
	for _, limit := range []int{20, 21, 1500, 4000} {
		exact := strings.Repeat("é", limit)
		if got := elideMiddle(exact, limit); got != exact {
			t.Errorf("limit %d: text at the limit was changed", limit)
		}
		long := "START" + strings.Repeat("é", limit) + "END"
		got := elideMiddle(long, limit)
		head, tail, found := strings.Cut(got, "\n[...]\n")
		if !found || !utf8.ValidString(got) || utf8.RuneCountInString(got) != limit {
			t.Fatalf("limit %d: got %d characters, elided %v", limit, utf8.RuneCountInString(got), found)
		}
		if !strings.HasPrefix(head, "START") || !strings.HasSuffix(tail, "END") {
			t.Errorf("limit %d: lost an end: %q ... %q", limit, head, tail)
		}
		if diff := utf8.RuneCountInString(head) - utf8.RuneCountInString(tail); diff < 0 || diff > 1 {
			t.Errorf("limit %d: halves differ by %d", limit, diff)
		}
	}
}
