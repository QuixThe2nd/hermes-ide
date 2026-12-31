package jevnotices

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"maps"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"testing"
	"unicode/utf8"
)

func deliveryReply(finished, waitUser, waitBackground any) string {
	noul := func(value any) map[string]any { return map[string]any{"type": "noul", "noul": value} }
	reply, _ := json.Marshal(map[string]any{"answers": map[string]any{
		"finished": noul(finished), "wait_user": noul(waitUser), "wait_bg": noul(waitBackground),
	}})
	return string(reply)
}

// deliveryServer replies to every request with status and body, and records
// the decoded payloads.
func deliveryServer(t *testing.T, status int, body string) (*httptest.Server, *[]map[string]any) {
	t.Helper()
	var payloads []map[string]any
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var payload map[string]any
		if err := json.NewDecoder(r.Body).Decode(&payload); err != nil {
			t.Errorf("request JSON: %v", err)
		}
		payloads = append(payloads, payload)
		w.WriteHeader(status)
		fmt.Fprint(w, body)
	}))
	t.Cleanup(server.Close)
	return server, &payloads
}

func deliveryRequest() GoalDeliveryRequest {
	return GoalDeliveryRequest{
		UserMessages: []string{"fix the proxy"}, FinalResponse: "I looked at the config.", Credential: "k",
	}
}

func TestGoalDeliveryDecisionTable(t *testing.T) {
	const below = 0.49999
	tests := []struct {
		name                               string
		finished, waitUser, waitBackground float64
		forcedTurns                        int
		want                               GoalDecision
	}{
		{"nothing holds", 0, 0, 0, 0, GoalContinue},
		{"all just below the threshold", below, below, below, 0, GoalContinue},
		{"allowance used", below, below, below, 1, GoalStop},
		{"allowance overrun", 0, 0, 0, 7, GoalStop},
		{"finished at the threshold", 0.5, 0, 0, 0, GoalDone},
		{"finished outranks both waits", 0.5, 1, 1, 0, GoalDone},
		{"finished after the forced turn", 1, 0, 0, 1, GoalDone},
		{"user at the threshold", below, 0.5, 0, 0, GoalPause},
		{"user outranks background", below, 0.5, 1, 0, GoalPause},
		{"user after the forced turn", 0, 1, 0, 1, GoalPause},
		{"background at the threshold", below, below, 0.5, 0, GoalWait},
		{"background after the forced turn", 0, 0, 1, 1, GoalWait},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			server, payloads := deliveryServer(t, http.StatusOK, deliveryReply(test.finished, test.waitUser, test.waitBackground))
			request := deliveryRequest()
			request.ForcedTurns = test.forcedTurns
			got := EvaluateGoalDelivery(context.Background(), server.Client(), server.URL, request)
			want := GoalDeliveryResult{
				Decision: test.want, Finished: test.finished, WaitUser: test.waitUser, WaitBackground: test.waitBackground,
			}
			if got != want {
				t.Errorf("got %+v, want %+v", got, want)
			}
			if len(*payloads) != 1 {
				t.Errorf("sent %d requests, want one for all three questions", len(*payloads))
			}
		})
	}
}

func TestGoalDeliveryRequestCarriesQuestionsAndState(t *testing.T) {
	server, payloads := deliveryServer(t, http.StatusOK, deliveryReply(0, 0, 0))
	request := deliveryRequest()
	longMessage := "START" + strings.Repeat("m", 5000) + "END"
	request.UserMessages = []string{
		"too old", "[Ana] " + longMessage, "[Ana] [IMPORTANT: Background process 7 completed]", "[Ana] still broken", "go on",
	}
	request.FinalResponse = "OPENING" + strings.Repeat("r", 9000) + "CLOSING"
	EvaluateGoalDelivery(context.Background(), server.Client(), server.URL, request)

	payload := (*payloads)[0]
	if payload["model"] != JEVModel {
		t.Errorf("model = %v, want %q", payload["model"], JEVModel)
	}
	questions := payload["questions"].(map[string]any)
	wantQuestions := map[string]string{
		"finished":  "Was what the user requested finished?",
		"wait_user": "Is the assistant waiting for the user to answer, decide, approve or do something?",
		"wait_bg":   "Is the remaining work already running in the background, such as a build, download, test run or another agent?",
	}
	if got, want := slices.Sorted(maps.Keys(questions)), slices.Sorted(maps.Keys(wantQuestions)); !slices.Equal(got, want) {
		t.Fatalf("questions = %q, want %q", got, want)
	}
	for name, text := range wantQuestions {
		if question := questions[name].(map[string]any); question["type"] != "noul" || question["instructions"] != text {
			t.Errorf("%s = %v, want noul %q", name, question, text)
		}
	}

	state := payload["state"].(map[string]any)
	if got := slices.Sorted(maps.Keys(state)); !slices.Equal(got, []string{"assistant_final_reply", "recent_user_messages_oldest_first"}) {
		t.Errorf("state keys = %q", got)
	}
	messages := state["recent_user_messages_oldest_first"].([]any)
	if len(messages) != 3 || messages[1] != "still broken" || messages[2] != "go on" {
		t.Fatalf("messages = %v", messages)
	}
	for text, want := range map[string]struct {
		start, end string
		limit      int
	}{
		messages[0].(string):                    {"START", "END", 1500},
		state["assistant_final_reply"].(string): {"OPENING", "CLOSING", 4000},
	} {
		if utf8.RuneCountInString(text) != want.limit || !strings.HasPrefix(text, want.start) ||
			!strings.HasSuffix(text, want.end) || !strings.Contains(text, "\n[...]\n") {
			t.Errorf("want both ends of the text in %d characters, got %d: %.20q ... %q",
				want.limit, utf8.RuneCountInString(text), text, text[len(text)-20:])
		}
	}
}

func TestGoalDeliveryFailuresRetryOnceAndStop(t *testing.T) {
	answers := func(finished string) string {
		return `{"answers":{"finished":` + finished + `,"wait_user":{"noul":0},"wait_bg":{"noul":0}}}`
	}
	tests := []struct {
		name   string
		status int
		body   string
		want   string
	}{
		{"server error", 503, deliveryReply(0, 0, 0), "http_503"},
		{"unauthorized", 401, "", "http_401"},
		{"not JSON", 200, "<html>", "invalid_json"},
		{"empty object", 200, "{}", "schema_mismatch"},
		{"null answers", 200, `{"answers":null}`, "schema_mismatch"},
		{"missing answer", 200, `{"answers":{"finished":{"noul":0},"wait_user":{"noul":0}}}`, "schema_mismatch"},
		{"null answer", 200, answers(`null`), "schema_mismatch"},
		{"scalar answer", 200, answers(`0.2`), "schema_mismatch"},
		{"missing probability", 200, answers(`{"type":"noul"}`), "schema_mismatch"},
		{"null probability", 200, answers(`{"noul":null}`), "schema_mismatch"},
		{"text probability", 200, answers(`{"noul":"0.2"}`), "schema_mismatch"},
		{"boolean probability", 200, answers(`{"noul":false}`), "schema_mismatch"},
		{"negative", 200, answers(`{"noul":-0.01}`), "schema_mismatch"},
		{"above one", 200, answers(`{"noul":1.01}`), "schema_mismatch"},
		{"too large to represent", 200, answers(`{"noul":1e999}`), "schema_mismatch"},
		{"another answer type", 200, answers(`{"type":"choice","noul":0.2}`), "schema_mismatch"},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			server, payloads := deliveryServer(t, test.status, test.body)
			got := EvaluateGoalDelivery(context.Background(), server.Client(), server.URL, deliveryRequest())
			if want := (GoalDeliveryResult{Decision: GoalStop, Error: test.want}); got != want {
				t.Errorf("got %+v, want %+v", got, want)
			}
			if len(*payloads) != 2 {
				t.Errorf("sent %d requests, want one retry", len(*payloads))
			}
		})
	}
}

func TestGoalDeliveryTransportFailureNeverLeaksDetail(t *testing.T) {
	client := &http.Client{Transport: roundTripFunc(func(*http.Request) (*http.Response, error) {
		return nil, errors.New("dial secret-host: refused")
	})}
	got := EvaluateGoalDelivery(context.Background(), client, "http://unreachable.test", deliveryRequest())
	if want := (GoalDeliveryResult{Decision: GoalStop, Error: "transport_error"}); got != want {
		t.Errorf("got %+v, want %+v", got, want)
	}
}

func TestGoalDeliveryRecoversOnTheRetry(t *testing.T) {
	calls := 0
	client := &http.Client{Transport: roundTripFunc(func(r *http.Request) (*http.Response, error) {
		calls++
		body := `{"answers":{}}`
		if calls == 2 {
			body = deliveryReply(0.1, 0.2, 0.3)
		}
		return &http.Response{StatusCode: 200, Header: http.Header{}, Body: io.NopCloser(strings.NewReader(body)), Request: r}, nil
	})}
	got := EvaluateGoalDelivery(context.Background(), client, "http://jev.test", deliveryRequest())
	if want := (GoalDeliveryResult{Decision: GoalContinue, Finished: 0.1, WaitUser: 0.2, WaitBackground: 0.3}); got != want || calls != 2 {
		t.Errorf("got %+v after %d calls, want %+v after 2", got, calls, want)
	}
}

func TestGoalDeliveryFallsBackToTheGoalText(t *testing.T) {
	for name, rows := range map[string][]string{
		"no rows":         nil,
		"unreadable rows": {"[IMPORTANT: The \"ops\" skill is auto-loaded. Follow its instructions for this session.]\n\nBody\n\nfix the proxy"},
		"readable rows":   {"fix the proxy"},
	} {
		t.Run(name, func(t *testing.T) {
			server, payloads := deliveryServer(t, http.StatusOK, deliveryReply(1, 0, 0))
			request := deliveryRequest()
			request.UserMessages, request.Goal = rows, "[Ana] fix the proxy"
			got := EvaluateGoalDelivery(context.Background(), server.Client(), server.URL, request)
			if got.Decision != GoalDone {
				t.Fatalf("got %+v, want done", got)
			}
			state := (*payloads)[0]["state"].(map[string]any)
			if messages := state["recent_user_messages_oldest_first"].([]any); len(messages) != 1 || messages[0] != "fix the proxy" {
				t.Errorf("messages = %q", messages)
			}
		})
	}
}

func TestGoalDeliveryFailedGateSpendsTheAllowanceWithoutARequest(t *testing.T) {
	server, payloads := deliveryServer(t, http.StatusOK, deliveryReply(1, 1, 1))
	for forcedTurns, want := range []GoalDecision{GoalContinue, GoalStop} {
		request := deliveryRequest()
		request.GateFailed, request.ForcedTurns = true, forcedTurns
		if got := EvaluateGoalDelivery(context.Background(), server.Client(), server.URL, request); got != (GoalDeliveryResult{Decision: want}) {
			t.Errorf("after %d forced turns: got %+v, want %s", forcedTurns, got, want)
		}
	}
	if len(*payloads) != 0 {
		t.Errorf("a failed gate sent %d requests", len(*payloads))
	}
}

func TestGoalDeliveryInvalidInputMakesNoRequest(t *testing.T) {
	server, payloads := deliveryServer(t, http.StatusOK, deliveryReply(0, 0, 0))
	tests := []struct {
		name   string
		change func(*GoalDeliveryRequest)
		want   string
	}{
		{"no rows", func(r *GoalDeliveryRequest) { r.UserMessages = nil }, "no_user_messages"},
		{"only a notice", func(r *GoalDeliveryRequest) {
			r.UserMessages = []string{"[Ana] [IMPORTANT: Background process 7 completed]"}
		}, "no_user_messages"},
		{"blank reply", func(r *GoalDeliveryRequest) { r.FinalResponse = " \n" }, "empty_response"},
		{"blank credential", func(r *GoalDeliveryRequest) { r.Credential = " " }, "missing_credential"},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			request := deliveryRequest()
			test.change(&request)
			got := EvaluateGoalDelivery(context.Background(), server.Client(), server.URL, request)
			if want := (GoalDeliveryResult{Decision: GoalStop, Error: test.want}); got != want {
				t.Errorf("got %+v, want %+v", got, want)
			}
		})
	}
	want := GoalDeliveryResult{Decision: GoalStop, Error: "invalid_transport"}
	if got := EvaluateGoalDelivery(context.Background(), nil, server.URL, deliveryRequest()); got != want {
		t.Errorf("nil client: got %+v", got)
	}
	if got := EvaluateGoalDelivery(context.Background(), server.Client(), " ", deliveryRequest()); got != want {
		t.Errorf("blank endpoint: got %+v", got)
	}
	if len(*payloads) != 0 {
		t.Errorf("invalid input sent %d requests", len(*payloads))
	}
}
