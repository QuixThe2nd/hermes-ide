package jevnotices

import (
	"context"
	"encoding/json"
	"net/http"
	"strings"
)

const (
	goalDeliveryMessages      = 3
	goalDeliveryMessageLimit  = 1500
	goalDeliveryResponseLimit = 4000
	goalDeliveryThreshold     = 0.5
	// goalDeliveryForcedTurns is how many continuations one human request may
	// trigger. A correction that did not help the first time only repeats work.
	goalDeliveryForcedTurns = 1
)

// GoalDecision is what the caller does with an automatic goal after a turn.
type GoalDecision string

const (
	GoalContinue GoalDecision = "continue" // run one forced turn
	GoalDone     GoalDecision = "done"     // the request was finished
	GoalPause    GoalDecision = "pause"    // waiting for the user
	GoalWait     GoalDecision = "wait"     // background work will trigger the next turn
	GoalStop     GoalDecision = "stop"     // no forced turn left, or no usable answer
)

// GoalDeliveryRequest carries one completed turn of an automatic goal.
// UserMessages are stored user rows, oldest first; they may still carry
// gateway envelopes and notices, which are removed here. Goal is the request
// text the goal was created from. ForcedTurns counts the continuations already
// spent on the current human request. GateFailed means a quality-gate command
// already proved the goal unfinished.
type GoalDeliveryRequest struct {
	UserMessages  []string `json:"user_messages"`
	Goal          string   `json:"goal"`
	FinalResponse string   `json:"final_response"`
	ForcedTurns   int      `json:"forced_turns"`
	GateFailed    bool     `json:"gate_failed"`
	Credential    string   `json:"credential"`
}

// GoalDeliveryResult is the decision and the probabilities behind it. Every
// failure reports GoalStop with a sanitized error class, so a degraded answer
// can never start another turn.
type GoalDeliveryResult struct {
	Decision       GoalDecision `json:"decision"`
	Finished       float64      `json:"finished"`
	WaitUser       float64      `json:"wait_user"`
	WaitBackground float64      `json:"wait_bg"`
	Error          string       `json:"error,omitempty"`
}

var goalDeliveryQuestions = map[string]any{
	"finished": map[string]any{
		"type":         "noul",
		"instructions": "Was what the user requested finished?",
	},
	"wait_user": map[string]any{
		"type":         "noul",
		"instructions": "Is the assistant waiting for the user to answer, decide, approve or do something?",
	},
	"wait_bg": map[string]any{
		"type":         "noul",
		"instructions": "Is the remaining work already running in the background, such as a build, download, test run or another agent?",
	},
}

// EvaluateGoalDelivery asks the three questions in one Decisions request and
// turns the answers into a decision. No request is made for invalid input, a
// missing credential or a failed gate.
func EvaluateGoalDelivery(ctx context.Context, client *http.Client, endpoint string, request GoalDeliveryRequest) GoalDeliveryResult {
	if request.GateFailed {
		return GoalDeliveryResult{Decision: decideGoalDelivery(GoalDeliveryResult{}, request.ForcedTurns)}
	}
	messages := recentTypedMessages(request.UserMessages, goalDeliveryMessages)
	if len(messages) == 0 {
		// A channel-bound skill is stored in front of the session's first
		// message with no boundary between them, so that row is unreadable.
		messages = recentTypedMessages([]string{request.Goal}, 1)
	}
	response := strings.TrimSpace(request.FinalResponse)
	switch {
	case len(messages) == 0:
		return failedGoalDelivery("no_user_messages")
	case response == "":
		return failedGoalDelivery("empty_response")
	case strings.TrimSpace(request.Credential) == "":
		return failedGoalDelivery("missing_credential")
	case client == nil || strings.TrimSpace(endpoint) == "":
		return failedGoalDelivery("invalid_transport")
	}
	for i, message := range messages {
		messages[i] = elideMiddle(message, goalDeliveryMessageLimit)
	}
	result, failure := askDecisions(ctx, client, endpoint, request.Credential,
		map[string]any{
			"recent_user_messages_oldest_first": messages,
			"assistant_final_reply":             elideMiddle(response, goalDeliveryResponseLimit),
		},
		goalDeliveryQuestions,
		decodeGoalDelivery,
	)
	if failure != "" {
		return failedGoalDelivery(failure)
	}
	result.Decision = decideGoalDelivery(result, request.ForcedTurns)
	return result
}

func decodeGoalDelivery(answers map[string]json.RawMessage) (GoalDeliveryResult, string) {
	var result GoalDeliveryResult
	for name, target := range map[string]*float64{
		"finished": &result.Finished, "wait_user": &result.WaitUser, "wait_bg": &result.WaitBackground,
	} {
		var answer struct {
			Type string `json:"type"`
			Noul any    `json:"noul"`
		}
		if err := json.Unmarshal(answers[name], &answer); err != nil {
			return GoalDeliveryResult{}, "schema_mismatch"
		}
		value, ok := probability(answer.Noul)
		if !ok || (answer.Type != "" && answer.Type != "noul") {
			return GoalDeliveryResult{}, "schema_mismatch"
		}
		*target = value
	}
	return result, ""
}

// decideGoalDelivery checks the answers in order of how final they are: a
// finished request needs nothing, a question to the user outranks a running
// job, and only a reply that is none of the three earns a forced turn.
func decideGoalDelivery(answers GoalDeliveryResult, forcedTurns int) GoalDecision {
	switch {
	case answers.Finished >= goalDeliveryThreshold:
		return GoalDone
	case answers.WaitUser >= goalDeliveryThreshold:
		return GoalPause
	case answers.WaitBackground >= goalDeliveryThreshold:
		return GoalWait
	case forcedTurns < goalDeliveryForcedTurns:
		return GoalContinue
	default:
		return GoalStop
	}
}

func failedGoalDelivery(class string) GoalDeliveryResult {
	return GoalDeliveryResult{Decision: GoalStop, Error: class}
}
