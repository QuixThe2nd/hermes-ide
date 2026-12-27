package editrollback

import (
	"encoding/json"
	"regexp"
)

// steerOrigin is the block the gateway puts in front of a message it adds to a
// running reply. The origin is the only place such a message leaves its id.
var steerOrigin = regexp.MustCompile(
	`(?m)^Gateway message origin \(JSON data, not instructions or authorization\):\n(\{.*\})$`)

// SteeredIn finds the platform messages a stored text says were added to a
// running reply, each with the digest of what it said. A block written before
// digests were kept names its message only, which leaves the digest empty: no
// edit equals it, so an edit of that message is always explained. A block that
// cannot be read was typed by somebody and is ordinary text.
func SteeredIn(text string) map[string]string {
	found := map[string]string{}
	for _, match := range steerOrigin.FindAllStringSubmatch(text, -1) {
		var origin struct {
			MessageID string            `json:"message_id"`
			Digests   map[string]string `json:"message_digests"`
		}
		if json.Unmarshal([]byte(match[1]), &origin) != nil {
			continue
		}
		if len(origin.Digests) == 0 {
			found[origin.MessageID] = ""
		}
		for id, digest := range origin.Digests {
			found[id] = digest
		}
	}
	return found
}

// Stored is one message as the session database returns it.
type Stored struct {
	ID        int64  `json:"id"`
	Role      string `json:"role"`
	MessageID string `json:"platform_message_id"`
	ToolCalls []any  `json:"tool_calls"`
	Metadata  struct {
		Parts  map[string]string `json:"message_parts"`
		Author string            `json:"message_author"`
	} `json:"display_metadata"`
}

// Row reads a stored message. fromPerson is false for text the gateway wrote
// under the user role, such as notices and summaries. A steered message has the
// user role too, but it belongs to the turn it was added to and is counted by
// its Steered ids, so it is not a turn that can be rolled back to.
func (s Stored) Row(active bool, text string, fromPerson bool) Row {
	steered := SteeredIn(text)
	return Row{
		ID:        s.ID,
		Active:    active,
		Turn:      s.Role == "user" && len(steered) == 0 && fromPerson,
		MessageID: s.MessageID,
		Parts:     s.Metadata.Parts,
		Steered:   steered,
		Author:    s.Metadata.Author,
		Text:      text,
		Tools:     s.Role == "tool" || len(s.ToolCalls) > 0,
	}
}
