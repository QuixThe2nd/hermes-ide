// Package goalcontract cuts goal continuations down to what context compaction
// may carry forward from them.
//
// A continuation is a user-role message written by the goal loop. It holds the
// user's goal and extra criteria, and a completion contract whose fields the
// user typed or an auxiliary model drafted. Quoting a drafted field as the
// user's turns an invented limit into a binding one; dropping a typed field
// loses a limit that may exist nowhere else. So only a field marked as drafted
// is dropped, and a field without a mark is kept and marked as unknown.
package goalcontract

import (
	"errors"
	"slices"
	"strings"
)

// Request is one message and the wording its continuations were rendered with.
// The renderer owns that wording and sends it along, so it has a single copy.
type Request struct {
	Text string `json:"text"`
	// Template is the continuation, with {goal} and {contract_block} slots.
	Template string `json:"template"`
	// Fields are the contract field labels, such as "Stop when blocked".
	Fields []string `json:"fields"`
	// Criterion starts the first extra criterion's line. The user wrote
	// everything from there to the end of the contract block.
	Criterion string `json:"criterion"`
	// Drafted and Unknown are the origins shown in brackets after a label.
	Drafted string `json:"drafted"`
	Unknown string `json:"unknown"`
}

// shape is a continuation template split around its slots.
type shape struct {
	title, goalLabel, heading, closing string
}

func parseTemplate(template string) (shape, error) {
	opening, rest, hasGoal := strings.Cut(template, "{goal}")
	heading, closing, hasContract := strings.Cut(rest, "{contract_block}")
	if !hasGoal || !hasContract || opening == "" || heading == "" || closing == "" {
		return shape{}, errors.New("template needs text around {goal} and {contract_block}")
	}
	goalLabel := strings.LastIndex(opening, "\n") + 1
	return shape{opening[:goalLabel], opening[goalLabel:], heading, closing}, nil
}

// locate finds the continuation that ends where segment ends.
func (s shape) locate(segment string) (before, goal, contract string, ok bool) {
	opening := s.title + s.goalLabel
	start := strings.LastIndex(segment, opening)
	if start < 0 {
		return "", "", "", false
	}
	goal, contract, ok = strings.Cut(segment[start+len(opening):], s.heading)
	return segment[:start], goal, contract, ok
}

// Reduce rewrites every contract continuation in the message and leaves all
// other text alone. The kept fields go ahead of the goal: compaction cuts long
// messages at the end, and the goal can be longer than the cut.
func Reduce(req Request) (string, error) {
	s, err := parseTemplate(req.Template)
	if err != nil {
		return "", err
	}
	segments := strings.Split(req.Text, s.closing)
	last := len(segments) - 1
	var out strings.Builder
	for _, segment := range segments[:last] {
		before, goal, contract, ok := s.locate(segment)
		if !ok {
			// Not a continuation: the message merely contains the closing text.
			out.WriteString(segment + s.closing)
			continue
		}
		fields, criteria := contract, ""
		if at := strings.Index(contract, "\n"+req.Criterion); at >= 0 {
			fields, criteria = contract[:at], contract[at:]
		}
		out.WriteString(before + s.title)
		for _, line := range req.keep(strings.Split(fields, "\n")) {
			out.WriteString(line + "\n")
		}
		out.WriteString(s.goalLabel + goal + criteria)
	}
	out.WriteString(segments[last])
	return out.String(), nil
}

// keep drops drafted field lines and marks unmarked ones. Anything else is a
// typed field, or more lines of a value stored before values were flattened.
func (req Request) keep(lines []string) []string {
	var kept []string
	for _, line := range lines {
		if field, ok := strings.CutPrefix(line, "- "); ok {
			label, value, _ := strings.Cut(field, ": ")
			name, drafted := strings.CutSuffix(label, " ("+req.Drafted+")")
			if slices.Contains(req.Fields, name) {
				if drafted {
					continue
				}
				line = "- " + name + " (" + req.Unknown + "): " + value
			}
		}
		kept = append(kept, line)
	}
	return kept
}
