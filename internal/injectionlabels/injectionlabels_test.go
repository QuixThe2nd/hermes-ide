package injectionlabels

import (
	"encoding/json"
	"fmt"
	"os"
	"reflect"
	"strings"
	"testing"
)

// The shared contract table (testdata/labels.json) is asserted from BOTH
// sides: these tests and the Python contract test
// (tests/gateway/test_context_injection_labels.py) read the same bytes, so
// the Go twin and gateway/context_injection_labels.py cannot drift apart.

// sharedTable mirrors testdata/labels.json.
type sharedTable struct {
	GenericLabel               string              `json:"generic_label"`
	KindLabels                 map[string]string   `json:"kind_labels"`
	KindDetailTemplates        map[string]string   `json:"kind_detail_templates"`
	SpilloverContinuationLabel string              `json:"spillover_continuation_label"`
	RecallStartLabel           string              `json:"recall_start_label"`
	RecallStartCases           []recallStartCase   `json:"recall_start_cases"`
	TextQueueGateCases         []textQueueGateCase `json:"text_queue_gate_cases"`
	LLMCallLabel               string              `json:"llm_call_label"`
	LLMCallCases               []llmCallCase       `json:"llm_call_cases"`
	LLMCallGateCases           []llmCallGateCase   `json:"llm_call_gate_cases"`
	LLMCallRetryCases          []llmCallRetryCase  `json:"llm_call_retry_cases"`
	Memory                     struct {
		Plain string `json:"plain"`
		One   string `json:"one"`
		Many  string `json:"many"`
	} `json:"memory"`
	SectionRowLabels struct {
		Rows           map[string]string `json:"rows"`
		EphemeralRow   string            `json:"ephemeral_row"`
		ToolSchemasRow string            `json:"tool_schemas_row"`
	} `json:"section_row_labels"`
	Cases             []sharedCase       `json:"cases"`
	ClassifierCases   []classifierCase   `json:"classifier_cases"`
	SessionCardCases  []sessionCardCase  `json:"session_card_cases"`
	EventCardCases    []eventCardCase    `json:"event_card_cases"`
	CompactionCases   []compactionCase   `json:"compaction_cases"`
	SpilloverCases    []spilloverCase    `json:"spillover_cases"`
	SummaryPrefixes   []string           `json:"summary_prefixes"`
	ContinuationCases []continuationCase `json:"continuation_cases"`
	PersistedTag      string             `json:"persisted_output_tag"`
}

// sessionCardCase is one manifest→(content, sha) expectation for
// SessionInventoryCard: the composition of the once-per-shape inventory
// and the sha gating key derived from it.
type sessionCardCase struct {
	Name          string    `json:"name"`
	Sections      []Section `json:"sections"`
	Ephemeral     bool      `json:"ephemeral"`
	ToolCount     int       `json:"tool_count"`
	ExpectContent string    `json:"expect_content"`
	ExpectSHA     string    `json:"expect_sha"`
	ExpectCard    Card      `json:"expect_card"`
}

// eventCardCase is one per-event payload-builder expectation: the exact
// card payload (kinds, content, char count, sources, meta) a producer
// owes for one injected fact.
type eventCardCase struct {
	Name    string `json:"name"`
	Op      string `json:"op"`
	Text    string `json:"text"`
	Stub    string `json:"stub"`
	Hints   string `json:"hints"`
	Summary string `json:"summary"`
	Kind    string `json:"kind"`
	Detail  string `json:"detail"`
	Content string `json:"content"`
	Expect  Card   `json:"expect"`
}

// compactionCase is one (before, after)→summary expectation for
// NewCompactionSummary: the skip/silent paths and the shapes that must
// classify.
type compactionCase struct {
	Name          string    `json:"name"`
	Before        []Message `json:"before"`
	After         []Message `json:"after"`
	ExpectSummary *string   `json:"expect_summary"`
}

// spilloverCase is one tool-result→stub expectation for the
// persisted-output detection: string results and multimodal parts lists.
type spilloverCase struct {
	Name       string     `json:"name"`
	Op         string     `json:"op"`
	Text       string     `json:"text"`
	Parts      []TextPart `json:"parts"`
	ExpectStub *string    `json:"expect_stub"`
}

// sharedCase is one kinds→heading-lines expectation. An absent kinds array
// is the legacy payload shape; an absent recalled_count means no usable
// count (plain memory heading); an absent meta map means no kind carried a
// detail.
type sharedCase struct {
	Name          string            `json:"name"`
	Kinds         []string          `json:"kinds"`
	MemorySourced bool              `json:"memory_sourced"`
	RecalledCount int               `json:"recalled_count"`
	Meta          map[string]string `json:"meta"`
	ExpectLines   []string          `json:"expect_lines"`
}

// continuationCase pins when a later chunk gets its own continuation label
// and when the card's existing heading must be retained.
type continuationCase struct {
	Name    string            `json:"name"`
	Kinds   []string          `json:"kinds"`
	Meta    map[string]string `json:"meta"`
	Default string            `json:"default"`
	Expect  string            `json:"expect"`
}

// classifierCase is one clean-user-message→(kind, detail) expectation for
// ClassifyUserMessage: goal continuations, skill invocations, and the
// negative shapes that must stay unclassified.
type classifierCase struct {
	Name         string `json:"name"`
	Text         string `json:"text"`
	ExpectKind   string `json:"expect_kind"`
	ExpectDetail string `json:"expect_detail"`
}

func loadTable(t *testing.T) sharedTable {
	t.Helper()
	raw, err := os.ReadFile("testdata/labels.json")
	if err != nil {
		t.Fatalf("read shared table: %v", err)
	}
	var table sharedTable
	if err := json.Unmarshal(raw, &table); err != nil {
		t.Fatalf("parse shared table: %v", err)
	}
	return table
}

// TestLabelsMatchSharedTable pins the label table itself: the generic label,
// every per-kind label, and the three memory heading forms must equal the
// shared table the Python contract test also reads.
func TestLabelsMatchSharedTable(t *testing.T) {
	table := loadTable(t)
	if GenericLabel != table.GenericLabel {
		t.Errorf("GenericLabel = %q, want %q", GenericLabel, table.GenericLabel)
	}
	if !reflect.DeepEqual(KindLabels, table.KindLabels) {
		t.Errorf("KindLabels = %q, want %q", KindLabels, table.KindLabels)
	}
	if SpilloverContinuationLabel != table.SpilloverContinuationLabel {
		t.Errorf("SpilloverContinuationLabel = %q, want %q", SpilloverContinuationLabel, table.SpilloverContinuationLabel)
	}
	if got := MemoryHeading(0); got != table.Memory.Plain {
		t.Errorf("MemoryHeading(0) = %q, want %q", got, table.Memory.Plain)
	}
	if got := MemoryHeading(1); got != table.Memory.One {
		t.Errorf("MemoryHeading(1) = %q, want %q", got, table.Memory.One)
	}
	if got := MemoryHeading(3); got != table.Memory.Many {
		t.Errorf("MemoryHeading(3) = %q, want %q", got, table.Memory.Many)
	}
}

// recallStartCase is one turn-shape → emit decision expectation for the
// recall-start status line: given the turn's gates, does the "recall is
// starting" line fire? The Python behavior test
// (tests/agent/test_turn_context.py) drives the same cases through the
// real turn prologue, so both twins prove the same gate.
type recallStartCase struct {
	Name         string `json:"name"`
	HasManager   bool   `json:"has_manager"`
	Incognito    bool   `json:"incognito"`
	Continuation bool   `json:"continuation"`
	Trivial      bool   `json:"trivial"`
	ExpectEmit   bool   `json:"expect_emit"`
}

// TestRecallStartLabelMatchSharedTable pins the recall-start lifecycle
// line against the shared table the Python contract test also reads: the
// two runtimes must announce the same bytes.
func TestRecallStartLabelMatchSharedTable(t *testing.T) {
	table := loadTable(t)
	if RecallStartLabel != table.RecallStartLabel {
		t.Errorf("RecallStartLabel = %q, want %q", RecallStartLabel, table.RecallStartLabel)
	}
}

// TestRecallStartLabelDistinctFromInjectionHeadings pins the relationship
// between the recall-start lifecycle line and the after-the-fact injection
// headings: the start line announces WORK IN PROGRESS and must never
// collide with a heading that claims bytes were injected, while sharing
// the 🧠 memory family prefix so the card reads as one surface.
func TestRecallStartLabelDistinctFromInjectionHeadings(t *testing.T) {
	if RecallStartLabel == GenericLabel {
		t.Errorf("RecallStartLabel = %q collides with the generic heading", RecallStartLabel)
	}
	for kind, label := range KindLabels {
		if RecallStartLabel == label {
			t.Errorf("RecallStartLabel = %q collides with the %q kind heading", RecallStartLabel, kind)
		}
	}
	for _, heading := range []string{MemoryHeading(0), MemoryHeading(1), MemoryHeading(3)} {
		if RecallStartLabel == heading {
			t.Errorf("RecallStartLabel = %q collides with memory heading %q", RecallStartLabel, heading)
		}
		if !strings.HasPrefix(RecallStartLabel, "🧠 ") || !strings.HasPrefix(heading, "🧠 ") {
			t.Errorf("recall-start line and memory heading %q left the 🧠 family", heading)
		}
	}
}

// TestRecallStartGateMatchSharedTable drives every shared-table case
// through the gate: a turn emits the line exactly when the recall prefetch
// will actually run.
func TestRecallStartGateMatchSharedTable(t *testing.T) {
	for _, tc := range loadTable(t).RecallStartCases {
		got := RecallStartGate(tc.HasManager, tc.Incognito, tc.Continuation, tc.Trivial)
		if got != tc.ExpectEmit {
			t.Errorf("%s: RecallStartGate(%v, %v, %v, %v) = %v, want %v",
				tc.Name, tc.HasManager, tc.Incognito, tc.Continuation, tc.Trivial, got, tc.ExpectEmit)
		}
	}
}

// TestRecallStartGateTruthTable exhausts the four gates: only the one
// combination with every gate open emits; each single closed gate — and
// every combination of closed gates — stays silent. This guards the
// contract "no line when the recall is skipped" independent of the shared
// table's spot cases.
func TestRecallStartGateTruthTable(t *testing.T) {
	for _, hasManager := range []bool{false, true} {
		for _, incognito := range []bool{false, true} {
			for _, continuation := range []bool{false, true} {
				for _, trivial := range []bool{false, true} {
					want := hasManager && !incognito && !continuation && !trivial
					if got := RecallStartGate(hasManager, incognito, continuation, trivial); got != want {
						t.Errorf("RecallStartGate(%v, %v, %v, %v) = %v, want %v",
							hasManager, incognito, continuation, trivial, got, want)
					}
				}
			}
		}
	}
}

// textQueueGateCase is one turn-shape → route expectation for a status
// line: may it take a place among the progress rows, or must it be sent on
// its own? The Python contract test drives the same cases through
// text_queue_gate and the running cmd/injectionlabels binary, so the twins
// cannot drift.
type textQueueGateCase struct {
	Name         string `json:"name"`
	ToolProgress bool   `json:"tool_progress"`
	HasQueue     bool   `json:"has_queue"`
	NativeCards  bool   `json:"native_cards"`
	CanEdit      bool   `json:"can_edit"`
	ExpectQueue  bool   `json:"expect_queue"`
}

// TestTextQueueGateMatchSharedTable drives every shared-table case through
// the gate.
func TestTextQueueGateMatchSharedTable(t *testing.T) {
	cases := loadTable(t).TextQueueGateCases
	if len(cases) == 0 {
		t.Fatal("shared table has no text_queue_gate_cases")
	}
	for _, tc := range cases {
		got := TextQueueGate(tc.ToolProgress, tc.HasQueue, tc.NativeCards, tc.CanEdit)
		if got != tc.ExpectQueue {
			t.Errorf("%s: TextQueueGate(%v, %v, %v, %v) = %v, want %v",
				tc.Name, tc.ToolProgress, tc.HasQueue, tc.NativeCards, tc.CanEdit, got, tc.ExpectQueue)
		}
	}
}

// TestTextQueueGateOpensForExactlyOneShape walks all sixteen turn shapes. A
// line queued where nothing renders text is lost without a trace, so only
// the editable text turn may open the gate.
func TestTextQueueGateOpensForExactlyOneShape(t *testing.T) {
	type shape struct{ toolProgress, hasQueue, nativeCards, canEdit bool }
	editableTextTurn := shape{toolProgress: true, hasQueue: true, canEdit: true}
	for bits := range 16 {
		s := shape{bits&1 != 0, bits&2 != 0, bits&4 != 0, bits&8 != 0}
		got := TextQueueGate(s.toolProgress, s.hasQueue, s.nativeCards, s.canEdit)
		if want := s == editableTextTurn; got != want {
			t.Errorf("TextQueueGate(%+v) = %v, want %v", s, got, want)
		}
	}
}

// llmCallCase is one (model, attempt)→progress-line expectation for
// LLMCallHeading: the line the gateway renders for one real provider call.
// The Python contract test (tests/gateway/test_context_injection_labels.py)
// drives the same cases through the Python twin AND the running
// cmd/injectionlabels binary, so both runtimes render identical bytes.
type llmCallCase struct {
	Name    string `json:"name"`
	Model   string `json:"model"`
	Attempt int    `json:"attempt"`
	Expect  string `json:"expect"`
}

// TestLLMCallLabelMatchSharedTable pins the per-call progress label against
// the shared table the Python contract test also reads: the two runtimes
// must announce the same bytes.
func TestLLMCallLabelMatchSharedTable(t *testing.T) {
	table := loadTable(t)
	if LLMCallLabel != table.LLMCallLabel {
		t.Errorf("LLMCallLabel = %q, want %q", LLMCallLabel, table.LLMCallLabel)
	}
}

// TestLLMCallLabelDistinctFromInjectionHeadings pins the relationship
// between the per-call progress line and the injection headings the same
// card renders: the line announces an outbound REQUEST and must never
// collide with a heading that claims bytes were injected into the context.
func TestLLMCallLabelDistinctFromInjectionHeadings(t *testing.T) {
	if LLMCallLabel == GenericLabel {
		t.Errorf("LLMCallLabel = %q collides with the generic heading", LLMCallLabel)
	}
	for kind, label := range KindLabels {
		if LLMCallLabel == label {
			t.Errorf("LLMCallLabel = %q collides with the %q kind heading", LLMCallLabel, kind)
		}
	}
	for _, heading := range []string{
		MemoryHeading(0), MemoryHeading(1), MemoryHeading(3),
		RecallStartLabel, SpilloverContinuationLabel,
	} {
		if LLMCallLabel == heading {
			t.Errorf("LLMCallLabel = %q collides with lifecycle heading %q", LLMCallLabel, heading)
		}
	}
}

// TestLLMCallHeadingMatchSharedTable drives every shared-table case through
// the heading: first tries name the model, retries are numbered, unknown
// models never leave empty parentheses.
func TestLLMCallHeadingMatchSharedTable(t *testing.T) {
	for _, tc := range loadTable(t).LLMCallCases {
		if got := LLMCallHeading(tc.Model, tc.Attempt); got != tc.Expect {
			t.Errorf("%s: LLMCallHeading(%q, %d) = %q, want %q",
				tc.Name, tc.Model, tc.Attempt, got, tc.Expect)
		}
	}
}

// TestLLMCallHeadingAttemptTruthTable exhausts the attempt boundary: any
// attempt ≤ 1 is the first try (no retry marker), every attempt above
// numbers the retry, with and without a model.
func TestLLMCallHeadingAttemptTruthTable(t *testing.T) {
	for _, model := range []string{"", "m", "openrouter/vendor/model"} {
		for _, attempt := range []int{-2, -1, 0, 1, 2, 3, 10} {
			got := LLMCallHeading(model, attempt)
			if !strings.HasPrefix(got, LLMCallLabel) {
				t.Errorf("LLMCallHeading(%q, %d) = %q lost the label", model, attempt, got)
			}
			hasRetry := strings.Contains(got, ", retry ") || strings.Contains(got, "(retry ")
			if want := attempt > 1; hasRetry != want {
				t.Errorf("LLMCallHeading(%q, %d) = %q, retry marker = %v, want %v",
					model, attempt, got, hasRetry, want)
			}
			hasModel := model != "" && strings.Contains(got, model)
			if want := model != ""; hasModel != want {
				t.Errorf("LLMCallHeading(%q, %d) = %q, model named = %v, want %v",
					model, attempt, got, hasModel, want)
			}
			if model == "" && strings.Contains(got, "()") {
				t.Errorf("LLMCallHeading(%q, %d) = %q rendered empty parentheses", model, attempt, got)
			}
		}
	}
}

// TestLLMCallHeadingSubstitutesVerbatim: the model string is display data,
// never a format directive — percent signs, braces, and parentheses render
// as-is, and the retry number always trails the model inside one pair of
// parentheses.
func TestLLMCallHeadingSubstitutesVerbatim(t *testing.T) {
	cases := []struct {
		name    string
		model   string
		attempt int
		expect  string
	}{
		{"percent_is_not_a_directive", "vendor/100%", 1, LLMCallLabel + " (vendor/100%)"},
		{"braces_render_as_is", "vendor/{model}", 2, LLMCallLabel + " (vendor/{model}, retry 2)"},
		{"nested_parens_render_as_is", "v/m (beta)", 3, LLMCallLabel + " (v/m (beta), retry 3)"},
		{"whitespace_only_model_is_kept", " ", 1, LLMCallLabel + " ( )"},
	}
	for _, c := range cases {
		if got := LLMCallHeading(c.model, c.attempt); got != c.expect {
			t.Errorf("%s: LLMCallHeading(%q, %d) = %q, want %q",
				c.name, c.model, c.attempt, got, c.expect)
		}
	}
}

// llmCallGateCase is one turn-shape → render decision for the per-call
// line: tool progress on, the run still current, no stop landed. The
// Python contract test drives the same cases through llm_call_gate and the
// running cmd/injectionlabels binary, so the twins cannot drift.
type llmCallGateCase struct {
	Name         string `json:"name"`
	ToolProgress bool   `json:"tool_progress"`
	RunCurrent   bool   `json:"run_current"`
	Interrupted  bool   `json:"interrupted"`
	ExpectEmit   bool   `json:"expect_emit"`
}

// TestLLMCallGateMatchSharedTable drives every shared-table case through
// the gate: the line renders exactly when the session shows tool progress,
// the run is still the current one, and no stop has landed.
func TestLLMCallGateMatchSharedTable(t *testing.T) {
	for _, tc := range loadTable(t).LLMCallGateCases {
		if got := LLMCallGate(tc.ToolProgress, tc.RunCurrent, tc.Interrupted); got != tc.ExpectEmit {
			t.Errorf("%s: LLMCallGate(%v, %v, %v) = %v, want %v",
				tc.Name, tc.ToolProgress, tc.RunCurrent, tc.Interrupted, got, tc.ExpectEmit)
		}
	}
}

// TestLLMCallGateTruthTable exhausts the three gates: only the one
// combination with every gate open renders; each single closed gate — and
// every combination of closed gates — stays silent. This guards the
// contract "no line when tool progress is off or the turn is over"
// independent of the shared table's spot cases.
func TestLLMCallGateTruthTable(t *testing.T) {
	for _, toolProgress := range []bool{false, true} {
		for _, runCurrent := range []bool{false, true} {
			for _, interrupted := range []bool{false, true} {
				want := toolProgress && runCurrent && !interrupted
				if got := LLMCallGate(toolProgress, runCurrent, interrupted); got != want {
					t.Errorf("LLMCallGate(%v, %v, %v) = %v, want %v",
						toolProgress, runCurrent, interrupted, got, want)
				}
			}
		}
	}
}

// llmCallRetryCase is one pinned-base + inner-retry → (attempt, emit)
// expectation for LLMCallRetryAttempt: the count continues exactly when
// the retry belongs to the announced request. BaseAttempt and Extra are
// `any` so the table can pin the boolean-decode rule (a JSON true is not
// a number on either side); toInt mirrors cmd/injectionlabels intValue.
// The Python contract test drives the same cases through
// llm_call_retry_attempt and the running binary, so the twins cannot
// drift.
type llmCallRetryCase struct {
	Name             string `json:"name"`
	BaseRequestID    string `json:"base_request_id"`
	CurrentRequestID string `json:"current_request_id"`
	BaseAttempt      any    `json:"base_attempt"`
	Extra            any    `json:"extra"`
	ExpectAttempt    int    `json:"expect_attempt"`
	ExpectEmit       bool   `json:"expect_emit"`
}

func toInt(v any) int {
	if f, ok := v.(float64); ok {
		return int(f)
	}
	return 0
}

// TestLLMCallRetryAttemptMatchSharedTable drives every shared-table case
// through the continuation rule: same-request retries count on from the
// outer row; stale, unpinned, cleared, and non-retry inputs stay silent.
func TestLLMCallRetryAttemptMatchSharedTable(t *testing.T) {
	for _, tc := range loadTable(t).LLMCallRetryCases {
		attempt, emit := LLMCallRetryAttempt(
			tc.BaseRequestID, tc.CurrentRequestID, toInt(tc.BaseAttempt), toInt(tc.Extra))
		if emit != tc.ExpectEmit || attempt != tc.ExpectAttempt {
			t.Errorf("%s: LLMCallRetryAttempt(%q, %q, %v, %v) = (%d, %v), want (%d, %v)",
				tc.Name, tc.BaseRequestID, tc.CurrentRequestID, tc.BaseAttempt, tc.Extra,
				attempt, emit, tc.ExpectAttempt, tc.ExpectEmit)
		}
	}
}

// TestLLMCallRetryAttemptTruthTable exhausts the numeric boundary: emit is
// exactly baseAttempt >= 1 && extra >= 1 && ids match and are non-empty,
// and every emitted attempt is the strict sum — never a reset, never an
// off-by-one against the announced row.
func TestLLMCallRetryAttemptTruthTable(t *testing.T) {
	for _, baseAttempt := range []int{-1, 0, 1, 2, 7} {
		for _, extra := range []int{-1, 0, 1, 2, 5} {
			attempt, emit := LLMCallRetryAttempt("t:api:1", "t:api:1", baseAttempt, extra)
			wantEmit := baseAttempt >= 1 && extra >= 1
			if emit != wantEmit {
				t.Errorf("LLMCallRetryAttempt(ids match, %d, %d) emit = %v, want %v",
					baseAttempt, extra, emit, wantEmit)
			}
			if emit && attempt != baseAttempt+extra {
				t.Errorf("LLMCallRetryAttempt(ids match, %d, %d) attempt = %d, want %d",
					baseAttempt, extra, attempt, baseAttempt+extra)
			}
			if !emit && attempt != 0 {
				t.Errorf("LLMCallRetryAttempt(ids match, %d, %d) silent attempt = %d, want 0",
					baseAttempt, extra, attempt)
			}
		}
	}
}

// TestLLMCallRetryAttemptRequiresTheAnnouncedRequest: the request id is
// the whole guard against a stale or auxiliary base speaking — any
// mismatch, an empty base, or an empty current id silences the row, while
// equal non-empty ids (verbatim bytes, however unusual) emit.
func TestLLMCallRetryAttemptRequiresTheAnnouncedRequest(t *testing.T) {
	cases := []struct {
		name    string
		base    string
		current string
		emit    bool
	}{
		{"equal ids emit", "t:api:9", "t:api:9", true},
		{"verbatim unusual ids emit", "x%20y (z)", "x%20y (z)", true},
		{"suffix mismatch silences", "t:api:1", "t:api:1:extra", false},
		{"prefix mismatch silences", "t:api:1", "turn:t:api:1", false},
		{"empty base silences", "", "t:api:1", false},
		{"empty current silences", "t:api:1", "", false},
		{"both empty silences", "", "", false},
	}
	for _, c := range cases {
		if _, emit := LLMCallRetryAttempt(c.base, c.current, 1, 1); emit != c.emit {
			t.Errorf("%s: LLMCallRetryAttempt(%q, %q, 1, 1) emit = %v, want %v",
				c.name, c.base, c.current, emit, c.emit)
		}
	}
}

// TestLLMCallRetryHeadingComposes: an emitted retry attempt feeds straight
// back into LLMCallHeading — the reconnect row renders with the announced
// call's model and the counted retry marker, never as a fresh first call.
func TestLLMCallRetryHeadingComposes(t *testing.T) {
	attempt, emit := LLMCallRetryAttempt("t:api:3", "t:api:3", 2, 1)
	if !emit {
		t.Fatal("a same-request resend must emit")
	}
	got := LLMCallHeading("gpt-5.2", attempt)
	want := LLMCallLabel + " (gpt-5.2, retry 3)"
	if got != want {
		t.Errorf("LLMCallHeading(gpt-5.2, %d) = %q, want %q", attempt, got, want)
	}
	if _, emit := LLMCallRetryAttempt("t:api:3", "t:api:4", 2, 1); emit {
		t.Error("a stale base must never reach the heading")
	}
}

// ExampleLLMCallRetryAttempt: the outer row announced attempt 2 on request
// t:api:3; the first reconnect inside that same call rows as attempt 3,
// while a retry arriving after the turn moved on stays silent.
func ExampleLLMCallRetryAttempt() {
	attempt, emit := LLMCallRetryAttempt("t:api:3", "t:api:3", 2, 1)
	fmt.Println(attempt, emit)
	attempt, emit = LLMCallRetryAttempt("t:api:3", "", 2, 1)
	fmt.Println(attempt, emit)
	// Output:
	// 3 true
	// 0 false
}

// TestKindDetailTemplatesMatchSharedTable pins the per-kind detail templates
// — kinds whose meta detail REPLACES the generic label tail instead of
// suffixing it ("🗂️ Injecting pkg/AGENTS.md", not
// "🗂️ Injecting directory context (pkg/AGENTS.md)") — against the shared
// table the Python contract test also reads.
func TestKindDetailTemplatesMatchSharedTable(t *testing.T) {
	table := loadTable(t)
	if !reflect.DeepEqual(KindDetailTemplates, table.KindDetailTemplates) {
		t.Errorf("KindDetailTemplates = %q, want %q", KindDetailTemplates, table.KindDetailTemplates)
	}
}

// TestFormatKindHeadingRendersDetailTemplate pins the template substitution:
// the detail lands in place of the generic tail, verbatim — a path with a
// percent sign or braces must never be reinterpreted as a format directive,
// and a kind without a template keeps the "label (detail)" suffix.
func TestFormatKindHeadingRendersDetailTemplate(t *testing.T) {
	cases := []struct {
		name   string
		kind   string
		detail string
		expect string
	}{
		{"single_file", "subdirectory", "pkg/AGENTS.md", "🗂️ Injecting pkg/AGENTS.md"},
		{"multiple_files", "subdirectory", "pkg/AGENTS.md, gateway/AGENTS.md", "🗂️ Injecting pkg/AGENTS.md, gateway/AGENTS.md"},
		{"percent_sign_is_not_a_directive", "subdirectory", "pkg/100%/AGENTS.md", "🗂️ Injecting pkg/100%/AGENTS.md"},
		{"braces_are_not_resubstituted", "subdirectory", "pkg/{detail}/AGENTS.md", "🗂️ Injecting pkg/{detail}/AGENTS.md"},
		{"blank_detail_keeps_table_label", "subdirectory", "", "🗂️ Injecting directory context"},
		{"kind_without_template_keeps_suffix", "skill", "research", "📚 Injecting skill (research)"},
	}
	for _, c := range cases {
		if got := FormatKindHeading(c.kind, KindLabels[c.kind], c.detail); got != c.expect {
			t.Errorf("%s: FormatKindHeading(%q, %q, %q) = %q, want %q",
				c.name, c.kind, KindLabels[c.kind], c.detail, got, c.expect)
		}
	}
}

// TestSectionRowLabelsMatchSharedTable pins the session-inventory row
// labels: the per-kind row table and the ephemeral/tool-schema row strings
// must equal the shared table the Python contract test also reads, so the
// twins' session cards cannot drift.
func TestSectionRowLabelsMatchSharedTable(t *testing.T) {
	table := loadTable(t)
	if !reflect.DeepEqual(SectionRowLabels, table.SectionRowLabels.Rows) {
		t.Errorf("SectionRowLabels = %q, want %q", SectionRowLabels, table.SectionRowLabels.Rows)
	}
	if EphemeralRow != table.SectionRowLabels.EphemeralRow {
		t.Errorf("EphemeralRow = %q, want %q", EphemeralRow, table.SectionRowLabels.EphemeralRow)
	}
	if ToolSchemasRow != table.SectionRowLabels.ToolSchemasRow {
		t.Errorf("ToolSchemasRow = %q, want %q", ToolSchemasRow, table.SectionRowLabels.ToolSchemasRow)
	}
}

// TestHeadingLinesMatchSharedTable drives HeadingLines through every case in
// the shared table: legacy payloads, unknown/blank kinds, the memory
// special case with and without counts, meta-suffixed headings, payload
// ordering, and output-line deduplication.
func TestHeadingLinesMatchSharedTable(t *testing.T) {
	for _, tc := range loadTable(t).Cases {
		got := HeadingLines(tc.Kinds, tc.MemorySourced, tc.RecalledCount, tc.Meta)
		if !reflect.DeepEqual(got, tc.ExpectLines) {
			t.Errorf("%s: HeadingLines(%q, memorySourced=%v, recalledCount=%d, meta=%q) = %q, want %q",
				tc.Name, tc.Kinds, tc.MemorySourced, tc.RecalledCount, tc.Meta, got, tc.ExpectLines)
		}
	}
}

// TestDetailTemplatesReferenceKnownKinds guards the template table against
// drift: a detail template keyed on a kind the label table does not know is
// dead configuration — HeadingLines only consults templates for kinds that
// already rendered a table label.
func TestDetailTemplatesReferenceKnownKinds(t *testing.T) {
	for kind := range KindDetailTemplates {
		if _, ok := KindLabels[kind]; !ok {
			t.Errorf("detail template for unknown kind %q — dead configuration", kind)
		}
	}
}

// TestSubdirectoryCardDetailMeta pins the card-side contract behind the
// heading template: the loaded file(s) land in meta so the display layer
// can name them, and a legacy producer without paths keeps the bare card
// (no empty meta key, which would suffix nothing).
func TestSubdirectoryCardDetailMeta(t *testing.T) {
	hints := "[Subdirectory context discovered: pkg/AGENTS.md]"
	cases := []struct {
		name   string
		detail string
		meta   map[string]string
	}{
		{"no_detail_keeps_bare_card", "", nil},
		{"single_file", "pkg/AGENTS.md", map[string]string{KindSubdir: "pkg/AGENTS.md"}},
		{"multiple_files_joined", "pkg/AGENTS.md, gateway/AGENTS.md",
			map[string]string{KindSubdir: "pkg/AGENTS.md, gateway/AGENTS.md"}},
	}
	for _, c := range cases {
		card := SubdirectoryCard(hints, c.detail)
		if !reflect.DeepEqual(card.Meta, c.meta) {
			t.Errorf("%s: SubdirectoryCard(%q, %q).Meta = %v, want %v",
				c.name, hints, c.detail, card.Meta, c.meta)
		}
		if card.Content != hints || card.InjectedChars != len([]rune(hints)) {
			t.Errorf("%s: content fields drifted: %+v", c.name, card)
		}
		if len(card.Kinds) != 1 || card.Kinds[0] != KindSubdir {
			t.Errorf("%s: kinds = %v, want [%q]", c.name, card.Kinds, KindSubdir)
		}
	}
}

func TestContinuationHeadingMatchSharedTable(t *testing.T) {
	for _, tc := range loadTable(t).ContinuationCases {
		got := ContinuationHeading(tc.Kinds, tc.Meta, tc.Default)
		if got != tc.Expect {
			t.Errorf("%s: ContinuationHeading(%q, %q, %q) = %q, want %q",
				tc.Name, tc.Kinds, tc.Meta, tc.Default, got, tc.Expect)
		}
	}
}

// TestClassifierMatchSharedTable drives ClassifyUserMessage through every
// anchored expectation in the shared table, both positive and negative.
func TestClassifierMatchSharedTable(t *testing.T) {
	for _, tc := range loadTable(t).ClassifierCases {
		kind, detail := ClassifyUserMessage(tc.Text)
		if kind != tc.ExpectKind || detail != tc.ExpectDetail {
			t.Errorf("%s: ClassifyUserMessage(%q) = (%q, %q), want (%q, %q)",
				tc.Name, tc.Text, kind, detail, tc.ExpectKind, tc.ExpectDetail)
		}
	}
}

// TestEveryKnownKindAppearsInSharedTable guards the fixture against drift:
// a kind added to KindLabels without a table entry (or vice versa) fails
// here and in the Python twin's same-shaped check.
func TestEveryKnownKindAppearsInSharedTable(t *testing.T) {
	table := loadTable(t)
	if len(KindLabels) != len(table.KindLabels) {
		t.Errorf("KindLabels has %d entries, shared table has %d", len(KindLabels), len(table.KindLabels))
	}
	for kind := range KindLabels {
		if _, ok := table.KindLabels[kind]; !ok {
			t.Errorf("kind %q missing from shared table", kind)
		}
	}
}

// TestNegativeCountRendersPlain pins the guard behind the counted form: only
// a positive discrete count is ever spoken.
func TestNegativeCountRendersPlain(t *testing.T) {
	if got := MemoryHeading(-2); got != "🧠 Injecting memory" {
		t.Errorf("MemoryHeading(-2) = %q, want the plain heading", got)
	}
}

// TestSavedNotesHeadingIsNeverCounted: the standing notes card is
// memory-sourced, so a stray recall count could reach its payload; whatever
// that count is, the card keeps its own label and never reads as a recall.
func TestSavedNotesHeadingIsNeverCounted(t *testing.T) {
	want := []string{KindLabels["saved_notes"]}
	for _, count := range []int{-1, 0, 1, 2, 3} {
		for _, memorySourced := range []bool{true, false} {
			got := HeadingLines([]string{"saved_notes"}, memorySourced, count, nil)
			if !reflect.DeepEqual(got, want) {
				t.Errorf("memorySourced=%v count=%d: got %q, want %q", memorySourced, count, got, want)
			}
		}
		if heading := MemoryHeading(count); heading == want[0] {
			t.Errorf("saved_notes label %q collides with the recall heading for %d", heading, count)
		}
	}
}

// TestStandingAndRecallCardsStayDistinct renders the two cards a first turn
// can emit: standing notes carry no count, recalled memories arrive as the
// memory kind with theirs. Exactly one of them speaks the count.
func TestStandingAndRecallCardsStayDistinct(t *testing.T) {
	got := append(
		HeadingLines([]string{"saved_notes"}, true, 0, nil),
		HeadingLines([]string{KindMemory}, true, 2, nil)...,
	)
	want := []string{"📌 Injecting saved notes", "🧠 Injecting 2 memories"}
	if !reflect.DeepEqual(got, want) {
		t.Errorf("first-turn cards = %q, want %q", got, want)
	}
}

// TestClassifierAnchorsMatchProducerBytes pins the anchors against the exact
// template bytes the producers emit, so a template edit upstream fails HERE
// (and in the Python twin) rather than silently un-classifying every goal
// or skill turn.
func TestClassifierAnchorsMatchProducerBytes(t *testing.T) {
	// hermes_cli/goals.py CONTINUATION_PROMPT_TEMPLATE renders the prefix
	// followed by "]" before the goal line.
	if kind, _ := ClassifyUserMessage("[Continuing toward your standing goal]\nGoal: ship"); kind != "goal" {
		t.Errorf("plain continuation template did not classify as goal: %q", kind)
	}
	// agent/skill_commands.py build_skill_invocation_message embeds the
	// note mid-message; the first quoted name is the skill.
	if kind, detail := ClassifyUserMessage(
		`[IMPORTANT: The user has invoked the "dev-lanes" skill, indicating they want you to follow its instructions.]`,
	); kind != "skill" || detail != "dev-lanes" {
		t.Errorf("skill note classified as (%q, %q), want (skill, dev-lanes)", kind, detail)
	}
}

// TestSessionCardMatchSharedTable drives SessionInventoryCard through every
// composition case: manifest line rendering (bare and detailed), the
// ephemeral and tool-schema rows, the blank composition, and the sha gating
// key derived from the composed content — including that a shape change
// produces a different key.
func TestSessionCardMatchSharedTable(t *testing.T) {
	for _, c := range loadTable(t).SessionCardCases {
		card, got := SessionInventoryCard(c.Sections, c.Ephemeral, c.ToolCount)
		if got != c.ExpectSHA {
			t.Errorf("%s: sha = %s, want %s", c.Name, got, c.ExpectSHA)
		}
		if !reflect.DeepEqual(card, c.ExpectCard) {
			t.Errorf("%s: card = %+v, want %+v", c.Name, card, c.ExpectCard)
		}
	}
}

// TestSessionCardShapeChangeRekeys proves the gate the sha derivation buys:
// two manifests that differ by one section derive different keys, so the
// second shape fires its own card.
func TestSessionCardShapeChangeRekeys(t *testing.T) {
	table := loadTable(t).SessionCardCases
	var a, b *sessionCardCase
	for i := range table {
		switch table[i].Name {
		case "shape_change_alters_the_sha_a":
			a = &table[i]
		case "shape_change_alters_the_sha_b":
			b = &table[i]
		}
	}
	if a == nil || b == nil {
		t.Fatal("shared table lost the shape-change pair")
	}
	_, shaA := SessionInventoryCard(a.Sections, a.Ephemeral, a.ToolCount)
	_, shaB := SessionInventoryCard(b.Sections, b.Ephemeral, b.ToolCount)
	if shaA == shaB {
		t.Error("manifests differing by one section derived the same gating key")
	}
}

// TestEventCardsMatchSharedTable drives every per-event payload builder
// through its shared-table expectation: kinds, content, char count,
// sources, and the goal/skill meta detail.
func TestEventCardsMatchSharedTable(t *testing.T) {
	for _, c := range loadTable(t).EventCardCases {
		var card Card
		switch c.Op {
		case "steer":
			card = SteerCard(c.Text)
		case "spillover":
			card = SpilloverCard(c.Stub)
		case "subdirectory":
			card = SubdirectoryCard(c.Hints, c.Detail)
		case "compaction":
			card = CompactionCard(c.Summary)
		case "assembled":
			card = AssembledUserMessageCard(c.Kind, c.Detail, c.Content)
		default:
			t.Fatalf("unknown event op %q", c.Op)
		}
		if !reflect.DeepEqual(card, c.Expect) {
			t.Errorf("%s: card = %+v, want %+v", c.Name, card, c.Expect)
		}
	}
}

// TestCompactionMatchSharedTable drives NewCompactionSummary through every
// commit/skip shape: new summaries extract, skip paths and byte-identical
// preserved summaries stay silent, metadata flags and legacy prefixes
// classify, and the FIRST new summary row wins.
func TestCompactionMatchSharedTable(t *testing.T) {
	for _, c := range loadTable(t).CompactionCases {
		summary, changed := NewCompactionSummary(c.Before, c.After)
		if c.ExpectSummary == nil {
			if changed {
				t.Errorf("%s: extracted %q, want silence", c.Name, summary)
			}
			continue
		}
		if !changed {
			t.Errorf("%s: stayed silent, want summary %q", c.Name, *c.ExpectSummary)
			continue
		}
		if summary != *c.ExpectSummary {
			t.Errorf("%s: summary = %q, want %q", c.Name, summary, *c.ExpectSummary)
		}
	}
}

// TestSpilloverMatchSharedTable drives the persisted-output detection: a
// string stub, a plain string, multimodal parts with and without a
// replaced text part.
func TestSpilloverMatchSharedTable(t *testing.T) {
	for _, c := range loadTable(t).SpilloverCases {
		var stub string
		var found bool
		switch c.Op {
		case "string":
			stub, found = c.Text, IsSpilledStub(c.Text)
		case "parts":
			stub, found = SpilledStubFromParts(c.Parts)
		default:
			t.Fatalf("unknown spillover op %q", c.Op)
		}
		if c.ExpectStub == nil {
			if found {
				t.Errorf("%s: detected stub %q, want none", c.Name, stub)
			}
			continue
		}
		if !found {
			t.Errorf("%s: missed stub %q", c.Name, *c.ExpectStub)
		} else if stub != *c.ExpectStub {
			t.Errorf("%s: stub = %q, want %q", c.Name, stub, *c.ExpectStub)
		}
	}
}

// TestSummaryPrefixesMatchSharedTable pins the compaction anchors: the Go
// twin's prefix set must equal the shared table the Python contract test
// checks against context_compressor's own constants, and the persisted-
// output tag likewise.
func TestSummaryPrefixesMatchSharedTable(t *testing.T) {
	table := loadTable(t)
	if !reflect.DeepEqual(SummaryPrefixes, table.SummaryPrefixes) {
		t.Error("SummaryPrefixes drifted from the shared table")
	}
	if PersistedOutputTag != table.PersistedTag {
		t.Errorf("PersistedOutputTag = %q, want %q", PersistedOutputTag, table.PersistedTag)
	}
}

// TestNewCompactionSummaryAbsentContentPin documents the degenerate row the
// Python twin can produce (a metadata-flagged summary with content None):
// it reports changed with an empty summary, never inventing bytes.
func TestNewCompactionSummaryAbsentContentPin(t *testing.T) {
	after := []Message{{Role: "user", CompressedSummary: true}}
	if summary, changed := NewCompactionSummary(nil, after); !changed || summary != "" {
		t.Errorf("absent-content summary = (%q, %v), want (\"\", true)", summary, changed)
	}
}
