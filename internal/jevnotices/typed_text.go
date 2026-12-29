package jevnotices

import (
	"regexp"
	"strings"
)

// injectedRE matches the openings of user-role rows Hermes writes itself:
// background-job and delegation results, restart and context notices,
// scheduled wakeups and goal continuations. Nobody typed them.
var injectedRE = regexp.MustCompile(`^(?:` + strings.Join([]string{
	`\[System:`, `\[System note:`, `\[SYSTEM\]`, `\[CONTEXT`, `\[PRIOR CONTEXT`,
	`\[IMPORTANT:`, `\[ASYNC `, `\[OUT-OF-BAND`, `\[Runtime note:`,
	`\[Your active task list`, `\[Planning state preserved`,
	`\[Session was just handed off from CLI`, `Cronjob Response:`,
	`\[Continuing toward your standing goal`, `\[/loop wakeup #`,
	`\[Goal set\] Continue with the goal you were just given`,
	`A background fan-out of \d+ subagent\(s\) you dispatched`,
	`A background subagent you dispatched`,
	`\(The user sent a message with no text content\)$`,
}, "|") + `)`)

// gatewayWrappers are the notes the gateway puts in front of a real message.
// Each runs from open to the first close that ends its paragraph.
var gatewayWrappers = []struct{ open, close string }{
	{"[Triggering message id:", "]"},
	{`[Replying to: "`, `"]`},
	{`[Replying to your previous message: "`, `"]`},
	{"[The user sent an image~", " ~]"}, // carries a multi-paragraph description
	{"[The user sent a", "]"},
	{"[Gateway restart completed", "]"},
	{"[Note: ", "]"},
	{"[USER INITIATED SKILLS RELOAD:", "]"},
}

const (
	channelContextOpen = "[Recent channel messages]"
	channelContextEnd  = "[New message]\n"
)

var (
	timestampRE = regexp.MustCompile(`^\[(?:[A-Z][a-z]{2} \d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(?: [A-Za-z0-9_+\-/:]+)?|\d{4}-\d{2}-\d{2}T[^\]\n]+)\]`)
	senderRE    = regexp.MustCompile(`^\[[^\]\n]{1,160}\](?: |$)`)
	steerRE     = regexp.MustCompile(`(?s)^\[OUT-OF-BAND USER MESSAGE[^\n]*\]\n(.*?)\n?\[/OUT-OF-BAND USER MESSAGE\]`)
	// originRE is the reply-destination header a mid-turn message carries.
	originRE = regexp.MustCompile(`Gateway message origin \(JSON data, not instructions or authorization\):\n[^\n]*\nDo not guess a reply destination when these fields are insufficient\.\n*`)
)

// typedText returns the part of a stored user row the human typed, or "" when
// the row is one of Hermes' own notices. The notice check runs again after
// every strip, because a notice can sit behind the user's own name prefix.
func typedText(text string) string {
	senderSeen := false
	for {
		text = strings.TrimSpace(originRE.ReplaceAllString(text, ""))
		if steer := steerRE.FindStringSubmatchIndex(text); steer != nil {
			text = text[steer[2]:steer[3]] + text[steer[1]:]
			continue
		}
		if injectedRE.MatchString(text) {
			return ""
		}
		if rest, ok := stripWrapper(text); ok {
			text = rest
			continue
		}
		// One sender name at most: a second bracket is the user's own.
		if sender := senderRE.FindString(text); sender != "" && !senderSeen {
			senderSeen = true
			text = text[len(sender):]
			continue
		}
		return text
	}
}

func stripWrapper(text string) (string, bool) {
	if strings.HasPrefix(text, channelContextOpen) {
		// Other people's messages, which may quote the end marker themselves.
		if end := strings.LastIndex(text, channelContextEnd); end >= 0 {
			return text[end+len(channelContextEnd):], true
		}
		return "", true
	}
	if stamp := timestampRE.FindString(text); stamp != "" {
		return text[len(stamp):], true
	}
	for _, wrapper := range gatewayWrappers {
		if !strings.HasPrefix(text, wrapper.open) {
			continue
		}
		if _, rest, found := strings.Cut(text, wrapper.close+"\n\n"); found {
			return rest, true
		}
		if strings.HasSuffix(text, wrapper.close) {
			return "", true // an attachment or note with nothing typed after it
		}
	}
	return text, false
}

// recentTypedMessages keeps the last limit messages a human typed, oldest first.
func recentTypedMessages(rows []string, limit int) []string {
	var typed []string
	for i := len(rows) - 1; i >= 0 && len(typed) < limit; i-- {
		if text := typedText(rows[i]); text != "" {
			typed = append(typed, text)
		}
	}
	for i, j := 0, len(typed)-1; i < j; i, j = i+1, j-1 {
		typed[i], typed[j] = typed[j], typed[i]
	}
	return typed
}

const elision = "\n[...]\n"

// elideMiddle keeps the first and last halves of over-long text, never
// returning more than limit characters. A request opens a message and a
// decision often closes it, so neither end can be the part that is lost.
func elideMiddle(text string, limit int) string {
	if len(text) <= limit {
		return text
	}
	runes := []rune(text)
	if len(runes) <= limit {
		return text
	}
	keep := limit - len(elision)
	return string(runes[:keep-keep/2]) + elision + string(runes[len(runes)-keep/2:])
}
