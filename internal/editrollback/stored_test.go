package editrollback

import (
	"encoding/json"
	"os"
	"path/filepath"
	"reflect"
	"testing"
)

// storedFile is the part of testdata/cases.json about reading stored messages
// and changing waiting ones.
type storedFile struct {
	Stored []struct {
		Name       string  `json:"name"`
		Message    Stored  `json:"message"`
		Text       string  `json:"text"`
		FromPerson bool    `json:"from_person"`
		Row        rowSpec `json:"row"`
	} `json:"stored"`
	Waiting []struct {
		Name   string      `json:"name"`
		Before waitingSpec `json:"before"`
		Edit   waitingSpec `json:"edit"`
		Result string      `json:"result"`
		After  waitingSpec `json:"after"`
	} `json:"waiting"`
}

type waitingSpec struct {
	Parts       [][3]string `json:"parts"`
	Text        string      `json:"text"`
	Author      string      `json:"author"`
	Attachments []string    `json:"attachments"`
}

func (s waitingSpec) waiting() Waiting {
	return Waiting{Parts: partsOf(s.Parts), Text: s.Text, Author: s.Author, Attachments: s.Attachments}
}

func loadStored(t *testing.T) storedFile {
	t.Helper()
	data, err := os.ReadFile(filepath.Join("testdata", "cases.json"))
	if err != nil {
		t.Fatalf("read shared case table: %v", err)
	}
	var table storedFile
	if err := json.Unmarshal(data, &table); err != nil {
		t.Fatalf("parse shared case table: %v", err)
	}
	if len(table.Stored) == 0 || len(table.Waiting) == 0 {
		t.Fatal("shared case table holds no stored or waiting messages")
	}
	return table
}

func TestStoredCases(t *testing.T) {
	for _, c := range loadStored(t).Stored {
		got, want := c.Message.Row(true, c.Text, c.FromPerson), rowsOf([]rowSpec{c.Row})[0]
		want.Text = c.Text
		if len(got.Steered) == 0 && len(want.Steered) == 0 {
			got.Steered, want.Steered = nil, nil
		}
		if !reflect.DeepEqual(got, want) {
			t.Errorf("%s: Row = %+v, want %+v", c.Name, got, want)
		}
	}
}

func TestWaitingCases(t *testing.T) {
	for _, c := range loadStored(t).Waiting {
		before := c.Before.waiting()
		waiting := before
		edited := c.Edit.Parts[0]
		edit := Edit{MessageID: edited[0], Digest: edited[1], Text: c.Edit.Text, Author: c.Edit.Author}
		if got := waiting.Replace(edit, c.Edit.Attachments); got != c.Result {
			t.Errorf("%s: Replace = %q, want %q", c.Name, got, c.Result)
		}
		if want := c.After.waiting(); !reflect.DeepEqual(waiting, want) {
			t.Errorf("%s: left %+v, want %+v", c.Name, waiting, want)
		}
		if !reflect.DeepEqual(before, c.Before.waiting()) {
			t.Errorf("%s: Replace changed the parts it was given", c.Name)
		}
	}
}

// A steered message must be found again by the same id in both of the places
// Decide looks: the running reply, and the row it was saved in.
func TestSteeredMessageIsExplainedBeforeAndAfterItIsSaved(t *testing.T) {
	text := "Gateway message origin (JSON data, not instructions or authorization):\n" +
		`{"message_id": "10", "message_digests": {"10": "` + Digest("old") + `"}}` + "\n\nold"
	saved := Stored{ID: 2, Role: "user"}.Row(true, text, true)
	running := &Running{MessageID: "9", Parts: map[string]string{"9": "x"}, Steered: SteeredIn(text)}
	for _, c := range []struct {
		name, text string
		want       Decision
	}{
		{"changed", "new", Decision{Action: Explain, Reason: Steered}},
		{"unchanged", "old", Decision{Action: Ignore}},
	} {
		edit := Edit{MessageID: "10", Author: "7", Text: c.text, Digest: Digest(c.text)}
		if got := Decide(edit, nil, running); got != c.want {
			t.Errorf("%s while running: Decide = %+v, want %+v", c.name, got, c.want)
		}
		if got := Decide(edit, []Row{saved}, nil); got != c.want {
			t.Errorf("%s once saved: Decide = %+v, want %+v", c.name, got, c.want)
		}
	}
}
