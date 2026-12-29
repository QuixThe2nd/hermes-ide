package main

import (
	"bytes"
	"encoding/json"
	"fmt"
	"strings"
	"testing"
)

type answer struct {
	Key, Action        string
	Memory, Next, Turn json.RawMessage
}

// Stored goals as hermes_cli/goals.py writes them, with fields the decision
// does not need.
const (
	timed = `{"goal":"ship it","status":"active","goal_id":"g","waiting_on_pid":null,"waiting_on_session":null,` +
		`"waiting_until":99.5,"waiting_on_delegations":1,"waiting_reason":"CI","waiting_since":40.0,` +
		`"delegation_deadlines":{"seen":90.0},"delegation_hold":false,"handled_delegations":["done"]}`
	session = `{"goal_id":"g","waiting_on_pid":null,"waiting_on_session":"proc_ci","waiting_until":0.0,"waiting_since":40.0}`
	pid     = `{"goal_id":"g","waiting_on_pid":7,"waiting_on_session":null,"waiting_until":0.0,"waiting_since":40.0}`
)

// pass sends one goal the way gateway/goal_wake.py does.
func pass(t *testing.T, at int, facts, stored, goal string) answer {
	t.Helper()
	in := fmt.Sprintf(`{"now":%d,"max_hold_seconds":1800,%s,"goals":[{"key":"sid","stored":%s,%s}]}`, at, facts, stored, goal)
	var out bytes.Buffer
	if err := run(strings.NewReader(in), &out); err != nil {
		t.Fatalf("run: %v", err)
	}
	var resp struct{ Goals []answer }
	if err := json.Unmarshal(out.Bytes(), &resp); err != nil || len(resp.Goals) != 1 || resp.Goals[0].Key != "sid" {
		t.Fatalf("response %q: %v", out.String(), err)
	}
	return resp.Goals[0]
}

const (
	quiet = `"gateways":` + alone + `,"queued":[null],"processes":[]`
	idle  = `"busy":false,"pid_alive":false,"workers":{},"memory":{}`
	// A gateway without another one, and one whose predecessor has not ended.
	alone     = `{"me":7,"home":"/home/a","recorded":7,"predecessor":0,"successors":[],"confirmed":[]}`
	restarted = `{"me":8,"home":"/home/a","recorded":0,"predecessor":0,"confirmed":[7],"successors":[` +
		`{"pid":8,"start_time":1,"gateway_home":"/home/a","predecessor_pid":7,"state":"attached"}]}`
)

func TestRunPlansOnlyAdmittedWakes(t *testing.T) {
	wake := pass(t, 100, quiet, timed, idle)
	var turn struct {
		IdleOnly  bool `json:"idle_only"`
		LocalOnly bool `json:"local_only"`
		Proxy     struct {
			FollowRedirects     *bool             `json:"follow_redirects"`
			SilentWithoutOutput bool              `json:"silent_without_output"`
			RestoreOn           map[string]string `json:"restore_on"`
		}
	}
	if err := json.Unmarshal(wake.Turn, &turn); err != nil || !turn.IdleOnly || !turn.LocalOnly {
		t.Fatalf("wake cannot safely be admitted: %s (%v)", wake.Turn, err)
	}
	if turn.Proxy.RestoreOn["503"] != "gateway_draining" || turn.Proxy.RestoreOn["429"] != "rate_limit_exceeded" || len(turn.Proxy.RestoreOn) != 2 {
		t.Fatalf("proxy must restore only on native admission refusals: %v", turn.Proxy.RestoreOn)
	}
	if turn.Proxy.FollowRedirects == nil || *turn.Proxy.FollowRedirects || !turn.Proxy.SilentWithoutOutput {
		t.Fatalf("a proxy wake must not redirect or invent output: %s", wake.Turn)
	}
	busy := strings.Replace(idle, `"busy":false`, `"busy":true`, 1)
	for _, goal := range []string{busy, strings.Replace(idle, `"workers":{}`, `"workers":{"worker":0}`, 1)} {
		if got := pass(t, 100, quiet, timed, goal); got.Action == "wake" || got.Turn != nil {
			t.Fatalf("%s must not start a turn: %+v", goal, got)
		}
	}
}

func TestRunKeepsQueuedResultAndIdleWakeSeparate(t *testing.T) {
	const request = `{"now":100,"max_hold_seconds":1800,"queued":["result"],"goals":[` +
		`{"key":"result","stored":` + timed + `},` +
		`{"key":"idle","stored":` + timed + `}]}`
	var out bytes.Buffer
	if err := run(strings.NewReader(request), &out); err != nil {
		t.Fatal(err)
	}
	var response struct{ Goals []answer }
	if err := json.Unmarshal(out.Bytes(), &response); err != nil || len(response.Goals) != 2 {
		t.Fatalf("response %q: %v", &out, err)
	}
	if held := response.Goals[0]; held.Key != "result" || held.Action != "wait" || held.Turn != nil || held.Next != nil {
		t.Errorf("queued result owns its chat: %+v", held)
	}
	if idle := response.Goals[1]; idle.Key != "idle" || idle.Action != "wake" || idle.Turn == nil || idle.Next == nil {
		t.Errorf("idle chat must wake independently: %+v", idle)
	}
}

// The gateway stamps refused_at into the memory object itself and returns the
// rest unread, so the wire names are a contract with gateway/goal_wake.py.
func TestRunCarriesMemoryAcrossPasses(t *testing.T) {
	remembering := func(memory string) string { return strings.Replace(idle, `"memory":{}`, `"memory":`+memory, 1) }
	if got := pass(t, 100, quiet, timed, idle); got.Action != "wake" {
		t.Fatalf("a fresh ended wait answered %q", got.Action)
	}
	refused := pass(t, 101, quiet, timed, remembering(`{"refused_at":100}`))
	if refused.Action != "wait" {
		t.Fatalf("a turn refused a second ago answered %q", refused.Action)
	}
	if got := pass(t, 116, quiet, timed, remembering(string(refused.Memory))); got.Action != "wake" {
		t.Fatalf("answered %q once the retry delay was over", got.Action)
	}
}

// The gateway writes "next" over the fields of its goal by name, so it has to
// name every field of the wait, and an empty map must not turn into null.
func TestRunNamesEveryFieldOfTheNextWait(t *testing.T) {
	const none = `{"waiting_on_pid":null,"waiting_on_session":null,"waiting_until":0,"waiting_on_delegations":0,` +
		`"waiting_reason":null,"waiting_since":0,"delegation_hold":false,"delegation_deadlines":%s}`
	working := strings.Replace(idle, `"workers":{}`, `"workers":{"worker":0.0}`, 1)
	for _, tc := range []struct{ name, stored, goal, action, next string }{
		{"resumed", timed, idle, "wake", fmt.Sprintf(none, `{"seen":90}`)},
		{"resumed without deadlines", session, idle, "wake", fmt.Sprintf(none, `{}`)},
		{"parked again", timed, working, "park", `{"waiting_on_pid":null,"waiting_on_session":null,"waiting_until":1900,` +
			`"waiting_on_delegations":0,"waiting_reason":"delegations","waiting_since":100,"delegation_hold":true,` +
			`"delegation_deadlines":{"worker":1900}}`},
		{"left alone", timed, strings.Replace(idle, `"busy":false`, `"busy":true`, 1), "wait", ""},
	} {
		if got := pass(t, 100, quiet, tc.stored, tc.goal); got.Action != tc.action || string(got.Next) != tc.next {
			t.Errorf("%s: %s with %s, want %s with %s", tc.name, got.Action, got.Next, tc.action, tc.next)
		}
	}
}

func TestRunReadsProcessFacts(t *testing.T) {
	registry := func(gateways, process string) string {
		return fmt.Sprintf(`"gateways":%s,"queued":[],"processes":[%s]`, gateways, process)
	}
	facts := func(status, more string) string {
		return fmt.Sprintf(`{"session_id":"proc_ci","pid":7,"command":"make","status":%q%s}`, status, more)
	}
	const owed = `,"notify_on_complete":true,"result_read":%v,"result_delivered":%v`
	for _, tc := range []struct{ facts, want string }{
		{registry(alone, facts("exited", fmt.Sprintf(owed, false, false))), "wait"},
		{registry(alone, facts("exited", fmt.Sprintf(owed, true, false))), "wake"},
		{registry(alone, facts("exited", fmt.Sprintf(owed, false, true))), "wake"},
		{registry(restarted, facts("exited", "")), "wake"},
		{registry(alone, `{"session_id":"proc_other","pid":null,"status":"running"}`), "wake"},
		{registry(restarted, ""), "wait"},
	} {
		for _, stored := range []string{session, pid} {
			if got := pass(t, 100, tc.facts, stored, idle); got.Action != tc.want {
				t.Errorf("%s for %s: got %q, want %q", tc.facts, stored, got.Action, tc.want)
			}
		}
	}
	for watchHit, want := range map[bool]string{false: "wait", true: "wake"} {
		running := registry(alone, facts("running", fmt.Sprintf(`,"watch_hit":%v`, watchHit)))
		if got := pass(t, 100, running, session, idle); got.Action != want {
			t.Errorf("running with watch hit %v: got %q, want %q", watchHit, got.Action, want)
		}
	}
	alive := strings.Replace(idle, `"pid_alive":false`, `"pid_alive":true`, 1)
	if got := pass(t, 100, quiet, pid, alive); got.Action != "wait" {
		t.Errorf("live pid: got %q", got.Action)
	}
	queued := strings.Replace(quiet, "[null]", `[null,"sid"]`, 1)
	if got := pass(t, 100, queued, timed, idle); got.Action != "wait" {
		t.Errorf("queued result: got %q", got.Action)
	}
}

func TestRunRejectsBadInput(t *testing.T) {
	for _, in := range []string{"{not json", `{"goals":[{"key":"sid"}]}`} {
		var out bytes.Buffer
		if err := run(strings.NewReader(in), &out); err == nil || out.Len() != 0 {
			t.Errorf("%q: err %v, output %q", in, err, out.String())
		}
	}
}
