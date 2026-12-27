package outboxnotice

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
)

type table struct {
	Channels []struct {
		Name    string  `json:"name"`
		Channel Channel `json:"channel"`
		Want    bool    `json:"want"`
	} `json:"channel_cases"`
	Failures []struct {
		Name    string `json:"name"`
		Status  int    `json:"status"`
		Refused bool   `json:"refused"`
	} `json:"failure_cases"`
}

func loadTable(t *testing.T) table {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join("testdata", "notice_cases.json"))
	if err != nil {
		t.Fatal(err)
	}
	var cases table
	if err := json.Unmarshal(raw, &cases); err != nil {
		t.Fatal(err)
	}
	if len(cases.Channels) == 0 || len(cases.Failures) == 0 {
		t.Fatal("notice_cases.json has an empty section")
	}
	return cases
}

func TestAppliesTable(t *testing.T) {
	for _, tc := range loadTable(t).Channels {
		t.Run(tc.Name, func(t *testing.T) {
			if got := Applies(tc.Channel); got != tc.Want {
				t.Errorf("Applies(%+v) = %v, want %v", tc.Channel, got, tc.Want)
			}
		})
	}
}

func TestRefusedTable(t *testing.T) {
	for _, tc := range loadTable(t).Failures {
		t.Run(tc.Name, func(t *testing.T) {
			if got := Refused(tc.Status); got != tc.Refused {
				t.Errorf("Refused(%d) = %v, want %v", tc.Status, got, tc.Refused)
			}
		})
	}
}

// home is one profile home plus what its owner has seen in the outbox.
type home struct {
	record    Record
	hasOutbox bool
	delivered int // notices certainly posted
	possible  int // notices that may have been posted
	owed      bool
}

func (h *home) connect(outcome string) {
	if !h.hasOutbox {
		return
	}
	next, send := Claim(h.record)
	h.record = next
	if !send {
		return
	}
	switch outcome {
	case "delivered":
		h.delivered++
		h.possible++
	case "timeout":
		h.possible++
		h.record = Settle(h.record, 0)
	case "server error":
		h.possible++
		h.record = Settle(h.record, 502)
	case "refused":
		h.record = Settle(h.record, 403)
	case "crash": // after the claim, before the outcome is known
		h.possible++
	}
}

func (h *home) provision() {
	h.record = Provision(h.record, h.hasOutbox)
	h.hasOutbox = true
}

// Whatever order restarts, failures and /sethomeserver happen in, an owner sees
// at most one notice, and only an owner who had an outbox before the release.
func TestEveryHistoryKeepsThePromise(t *testing.T) {
	events := []string{"provision", "delivered", "timeout", "server error", "refused", "crash"}
	var walk func(h home, depth int, history []string)
	walk = func(h home, depth int, history []string) {
		if h.possible > 1 {
			t.Fatalf("%q: %d notices may have been posted", history, h.possible)
		}
		if !h.owed && h.possible > 0 {
			t.Fatalf("%q: a new home server was told about a change it never saw", history)
		}
		if h.owed && h.possible == 0 {
			// Nothing can have arrived yet, so the next good connect must deliver.
			next := h
			next.connect("delivered")
			if next.delivered != 1 {
				t.Fatalf("%q: the notice is lost although nothing was posted", history)
			}
		}
		if depth == 0 {
			return
		}
		for _, event := range events {
			next := h
			if event == "provision" {
				next.provision()
			} else {
				next.connect(event)
			}
			walk(next, depth-1, append(history[:len(history):len(history)], event))
		}
	}
	walk(home{hasOutbox: true, owed: true}, 6, nil)
	walk(home{}, 6, nil)
}
