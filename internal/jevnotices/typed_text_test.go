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
	}
	envelopes := map[string]string{
		"bare": "", "sender": "[Ana] ", "timestamp and sender": "[Tue 2026-04-28 13:40:53 CEST] [Ana] ",
		"trigger and sender": triggerNote + "[Ana] ", "channel context": contextBlock + "[Ana] ",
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
