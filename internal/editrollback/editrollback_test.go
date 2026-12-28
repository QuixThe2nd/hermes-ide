package editrollback

import (
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
)

// caseFile mirrors testdata/cases.json: the SAME bytes the Python contract
// test (tests/gateway/test_edit_rollback_contract.py) reads.
type caseFile struct {
	Digests []struct {
		Name, Text, Digest string
	} `json:"digests"`
	Newer []struct {
		Name  string `json:"name"`
		Edit  string `json:"edit"`
		Seen  string `json:"seen"`
		Newer bool   `json:"newer"`
	} `json:"newer"`
	RawEdits []struct {
		Name      string  `json:"name"`
		MessageID string  `json:"message_id"`
		Micros    int64   `json:"micros"`
		Text      *string `json:"text"`
		Cached    *string `json:"cached"`
		FromBot   bool    `json:"from_bot"`
		EditID    string  `json:"edit_id"`
	} `json:"raw_edits"`
	Events []struct {
		Name      string    `json:"name"`
		EditID    string    `json:"edit_id"`
		Applied   bool      `json:"applied"`
		MessageID string    `json:"message_id"`
		Text      string    `json:"text"`
		Frame     string    `json:"frame"`
		Identity  [2]string `json:"identity"`
	} `json:"events"`
	Merges []struct {
		Name         string      `json:"name"`
		Parts        [][3]string `json:"parts"`
		Text         string      `json:"text"`
		Incoming     [][3]string `json:"incoming"`
		IncomingText string      `json:"incoming_text"`
		Merged       [][3]string `json:"merged"`
	} `json:"merges"`
	Replacements []struct {
		Name    string      `json:"name"`
		Parts   [][3]string `json:"parts"`
		Text    string      `json:"text"`
		Edited  [3]string   `json:"edited"`
		Result  [][3]string `json:"result"`
		NewText string      `json:"new_text"`
	} `json:"replacements"`
	Decisions []struct {
		Name       string       `json:"name"`
		Rows       []rowSpec    `json:"rows"`
		Running    *runningSpec `json:"running"`
		Unanswered bool         `json:"unanswered"`
		Decision   decisionSpec `json:"decision"`
	} `json:"decisions"`
	Retries []struct {
		Name   string            `json:"name"`
		Rows   []rowSpec         `json:"rows"`
		Parts  map[string]string `json:"parts"`
		Author string            `json:"author"`
	} `json:"retries"`
	Removals []struct {
		Name    string    `json:"name"`
		Rows    []rowSpec `json:"rows"`
		Turns   int       `json:"turns"`
		Edited  string    `json:"edited"`
		RowID   int64     `json:"row_id"`
		Removed []string  `json:"removed"`
	} `json:"removals"`
	Ledgers []struct {
		Name   string     `json:"name"`
		Steps  [][]string `json:"steps"`
		Due    []string   `json:"due"`
		Cursor string     `json:"cursor"`
	} `json:"ledgers"`
	Sequences []struct {
		Name        string       `json:"name"`
		Rows        []rowSpec    `json:"rows"`
		Running     *runningSpec `json:"running"`
		After       []rowSpec    `json:"after"`
		StopFails   bool         `json:"stop_fails"`
		Untouched   bool         `json:"untouched"`
		LoadFails   bool         `json:"load_fails"`
		SettleFails bool         `json:"settle_fails"`
		RewindFails bool         `json:"rewind_fails"`
		TakenAt     string       `json:"taken_at"`
		Ran         bool         `json:"ran"`
		Steps       []string     `json:"steps"`
	} `json:"sequences"`
	Handovers []struct {
		Name      string `json:"name"`
		Draining  bool   `json:"draining"`
		Replying  bool   `json:"replying"`
		Confirmed bool   `json:"confirmed"`
		HandsOver bool   `json:"hands_over"`
	} `json:"handovers"`
	Refusals []struct {
		Name      string `json:"name"`
		Draining  bool   `json:"draining"`
		Successor bool   `json:"successor"`
		Refuses   bool   `json:"refuses"`
	} `json:"refusals"`
	ConfirmTexts []struct {
		Later int    `json:"later"`
		Tools bool   `json:"tools"`
		Text  string `json:"text"`
	} `json:"confirm_texts"`
	ExplainTexts []struct {
		Reason string `json:"reason"`
		Text   string `json:"text"`
	} `json:"explain_texts"`
}

type rowSpec struct {
	ID        int64             `json:"id"`
	Compacted bool              `json:"compacted"`
	Turn      bool              `json:"turn"`
	MessageID string            `json:"message_id"`
	Parts     map[string]string `json:"parts"`
	Steered   map[string]string `json:"steered"`
	Author    string            `json:"author"`
	Text      string            `json:"text"`
	Tools     bool              `json:"tools"`
}

type runningSpec struct {
	MessageID string            `json:"message_id"`
	Parts     map[string]string `json:"parts"`
	Steered   map[string]string `json:"steered"`
	Author    string            `json:"author"`
	Tools     bool              `json:"tools"`
}

type decisionSpec struct {
	Action string `json:"action"`
	Reason string `json:"reason"`
	RowID  int64  `json:"row_id"`
	Later  int    `json:"later"`
	Tools  bool   `json:"tools"`
}

func loadCases(t *testing.T) caseFile {
	t.Helper()
	data, err := os.ReadFile(filepath.Join("testdata", "cases.json"))
	if err != nil {
		t.Fatalf("read shared case table: %v", err)
	}
	var table caseFile
	if err := json.Unmarshal(data, &table); err != nil {
		t.Fatalf("parse shared case table: %v", err)
	}
	if len(table.Decisions) == 0 || len(table.Sequences) == 0 {
		t.Fatal("shared case table holds no decisions or sequences")
	}
	return table
}

func rowsOf(specs []rowSpec) []Row {
	rows := make([]Row, 0, len(specs))
	for _, s := range specs {
		rows = append(rows, Row{
			ID: s.ID, Active: !s.Compacted, Turn: s.Turn, MessageID: s.MessageID, Parts: s.Parts,
			Steered: s.Steered, Author: s.Author, Text: s.Text, Tools: s.Tools,
		})
	}
	return rows
}

func runningOf(spec *runningSpec) *Running {
	if spec == nil {
		return nil
	}
	return &Running{
		MessageID: spec.MessageID, Parts: spec.Parts, Steered: spec.Steered,
		Author: spec.Author, Tools: spec.Tools,
	}
}

func partsOf(specs [][3]string) []Part {
	var parts []Part
	for _, s := range specs {
		parts = append(parts, Part{MessageID: s[0], Digest: s[1], Text: s[2]})
	}
	return parts
}

// tableEdit is the edit every decision and sequence case is about.
var tableEdit = Edit{MessageID: "10", Author: "7", Digest: "new", Text: "new text"}

func TestDigestCases(t *testing.T) {
	for _, c := range loadCases(t).Digests {
		if got := Digest(c.Text); got != c.Digest {
			t.Errorf("%s: Digest(%q) = %q, want %q", c.Name, c.Text, got, c.Digest)
		}
	}
}

func TestNewerCases(t *testing.T) {
	for _, c := range loadCases(t).Newer {
		if got := Newer(c.Edit, c.Seen); got != c.Newer {
			t.Errorf("%s: Newer(%q, %q) = %v", c.Name, c.Edit, c.Seen, got)
		}
	}
}

func TestRawEditCases(t *testing.T) {
	for _, c := range loadCases(t).RawEdits {
		raw := RawEdit{MessageID: c.MessageID, FromBot: c.FromBot, EditedMicros: c.Micros, BotID: "99"}
		if c.Text != nil {
			raw.HasText, raw.Text = true, *c.Text
		}
		if c.Cached != nil {
			raw.HasCached, raw.Cached = true, *c.Cached
		}
		if got := raw.Admit(); got != c.EditID {
			t.Errorf("%s: Admit() = %q, want %q", c.Name, got, c.EditID)
		}
	}
}

func TestEventCases(t *testing.T) {
	for _, c := range loadCases(t).Events {
		if got := FrameType(c.EditID, c.Applied); got != c.Frame {
			t.Errorf("%s: FrameType = %q, want %q", c.Name, got, c.Frame)
		}
		kind, value := EventIdentity(c.EditID, c.MessageID, c.Text)
		if got := [2]string{kind, value}; got != c.Identity {
			t.Errorf("%s: EventIdentity = %v, want %v", c.Name, got, c.Identity)
		}
	}
}

func TestMergeCases(t *testing.T) {
	for _, c := range loadCases(t).Merges {
		got := MergeParts(partsOf(c.Parts), c.Text, partsOf(c.Incoming), c.IncomingText)
		if want := partsOf(c.Merged); !reflect.DeepEqual(got, want) {
			t.Errorf("%s: MergeParts = %v, want %v", c.Name, got, want)
		}
	}
}

func TestReplacementCases(t *testing.T) {
	for _, c := range loadCases(t).Replacements {
		before := partsOf(c.Parts)
		edited := Part{MessageID: c.Edited[0], Digest: c.Edited[1], Text: c.Edited[2]}
		got, text, ok := ReplacePart(before, c.Text, edited)
		if want := partsOf(c.Result); ok != (c.Result != nil) || !reflect.DeepEqual(got, want) || text != c.NewText {
			t.Errorf("%s: ReplacePart = %v, %q, %v; want %v, %q", c.Name, got, text, ok, want, c.NewText)
		}
		if !reflect.DeepEqual(before, partsOf(c.Parts)) {
			t.Errorf("%s: ReplacePart changed the parts it was given", c.Name)
		}
	}
}

func TestDecisionCases(t *testing.T) {
	for _, c := range loadCases(t).Decisions {
		edit := tableEdit
		edit.Unanswered = c.Unanswered
		if got := Decide(edit, rowsOf(c.Rows), runningOf(c.Running)); got != Decision(c.Decision) {
			t.Errorf("%s: Decide = %+v, want %+v", c.Name, got, c.Decision)
		}
	}
}

func TestRetryCases(t *testing.T) {
	for _, c := range loadCases(t).Retries {
		parts, author := Retried(rowsOf(c.Rows))
		if !maps.Equal(parts, c.Parts) || author != c.Author {
			t.Errorf("%s: Retried = %v by %q, want %v by %q", c.Name, parts, author, c.Parts, c.Author)
		}
	}
}

func TestTextCases(t *testing.T) {
	table := loadCases(t)
	for _, c := range table.ConfirmTexts {
		if got := ConfirmText(c.Later, c.Tools); got != c.Text {
			t.Errorf("ConfirmText(%d, %v) = %q, want %q", c.Later, c.Tools, got, c.Text)
		}
	}
	for _, c := range table.ExplainTexts {
		if got := ExplainText(c.Reason); got != c.Text {
			t.Errorf("ExplainText(%q) = %q, want %q", c.Reason, got, c.Text)
		}
	}
}

// recorder writes down what Rollback asked of the session, in order.
type recorder struct {
	rows                                          []Row
	stopFails, loadFails, settleFails, rewindFail bool
	interrupted                                   bool
	takenAt                                       string // the step during which a command takes the session over
	taken                                         bool
	steps                                         []string
}

func (r *recorder) step(format string, args ...any) {
	r.steps = append(r.steps, fmt.Sprintf(format, args...))
	r.taken = r.taken || r.takenAt != "" && strings.HasPrefix(r.steps[len(r.steps)-1], r.takenAt)
}

func (r *recorder) Stop() error {
	r.step("stop")
	if r.stopFails {
		return errors.New("still writing")
	}
	return nil
}

func (r *recorder) Interrupted() bool { return r.interrupted }
func (r *recorder) Taken() bool       { return r.taken }

func (r *recorder) Load() ([]Row, error) {
	r.step("load")
	if r.loadFails {
		return nil, errors.New("database is locked")
	}
	return r.rows, nil
}

func (r *recorder) Settle(removed []string) error {
	r.step("%s", strings.Join(append([]string{"settle"}, removed...), " "))
	if r.settleFails {
		return errors.New("ledger is locked")
	}
	return nil
}

func (r *recorder) Restore() { r.step("restore") }
func (r *recorder) Drop()    { r.step("drop") }

func (r *recorder) Rewind(rowID int64) error {
	r.step("rewind %d", rowID)
	if r.rewindFail {
		return errors.New("history changed")
	}
	return nil
}

func (r *recorder) Say(text string) { r.step("say %s", text) }
func (r *recorder) Run()            { r.step("run") }
func (r *recorder) Release()        { r.step("release") }

func TestSequenceCases(t *testing.T) {
	for _, c := range loadCases(t).Sequences {
		rows, running, turn := rowsOf(c.Rows), runningOf(c.Running), ""
		if running != nil {
			turn = "reply-1"
		}
		seen := Take(rows, Decide(tableEdit, rows, running), turn)
		session := &recorder{
			rows: rows, stopFails: c.StopFails, loadFails: c.LoadFails, settleFails: c.SettleFails,
			rewindFail: c.RewindFails, interrupted: running != nil && !c.Untouched, takenAt: c.TakenAt,
		}
		if c.After != nil {
			session.rows = rowsOf(c.After)
		}
		ran := Rollback(tableEdit, seen, running, turn, session)
		if ran != c.Ran || !reflect.DeepEqual(session.steps, c.Steps) {
			t.Errorf("%s: ran %v\n got %q\nwant %q", c.Name, ran, session.steps, c.Steps)
		}
	}
}

func TestChangedRefusesAnotherReply(t *testing.T) {
	rows := []Row{
		{ID: 1, Active: true, Turn: true, MessageID: "10", Parts: map[string]string{"10": "old"}},
		{ID: 2, Active: true, Turn: true, MessageID: "11"},
	}
	decision := Decide(tableEdit, rows, nil)
	grown := append(append([]Row(nil), rows...), Row{ID: 3, Active: true})
	for _, c := range []struct {
		name         string
		asked, now   string
		rows         []Row
		wantsRefusal bool
	}{
		{"nothing ran and nothing runs", "", "", rows, false},
		{"the same reply still runs", "reply-1", "reply-1", rows, false},
		{"the same reply has saved more", "reply-1", "reply-1", grown, false},
		{"the reply ended without saving", "reply-1", "", rows, false},
		{"the reply ended and saved more", "reply-1", "", grown, true},
		{"a reply started since", "", "reply-1", rows, true},
		{"another reply took over", "reply-1", "reply-2", rows, true},
	} {
		seen := Take(rows, decision, c.asked)
		if got := seen.Changed(c.rows, decision, c.now); got != c.wantsRefusal {
			t.Errorf("%s: Changed = %v, want %v", c.name, got, c.wantsRefusal)
		}
	}
}

func TestChangedIgnoresSummarisedRows(t *testing.T) {
	rows := []Row{
		{ID: 1, Turn: true, MessageID: "8", Text: "in the archive"},
		{ID: 2, Active: true, Turn: true, MessageID: "10", Parts: map[string]string{"10": "old"}},
	}
	decision := Decide(tableEdit, rows, nil)
	seen := Take(rows, decision, "")
	if seen.Changed(rows[1:], decision, "") {
		t.Error("an archived row that is no longer listed counts as a change")
	}
}

func TestEditIDCarriesMessageAndTime(t *testing.T) {
	first, second := EditID("10", 1_700_000_000_000_000), EditID("10", 1_700_000_000_000_001)
	if first == second || !Newer(second, first) || Newer(first, second) {
		t.Errorf("edits one microsecond apart are not told apart: %q, %q", first, second)
	}
	if EditID("11", 5) == EditID("10", 5) {
		t.Error("two messages edited at the same moment share an id")
	}
}
