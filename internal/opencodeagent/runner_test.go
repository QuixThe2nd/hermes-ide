package opencodeagent

import (
	"errors"
	"fmt"
	"reflect"
	"strings"
	"testing"
)

// parse is the common happy-path helper: a string stream in, a parsed Run out.
func parse(t *testing.T, stream string) Run {
	t.Helper()
	run, err := ParseEvents(strings.NewReader(stream))
	if err != nil {
		t.Fatalf("ParseEvents returned error: %v", err)
	}
	return run
}

// toolLine builds one tool event line so denial/status tables stay readable.
func toolLine(name, status, message string) string {
	if message == "" {
		return fmt.Sprintf(
			`{"type":"tool","part":{"type":"tool","tool":%q,"state":{"status":%q}}}`,
			name, status)
	}
	return fmt.Sprintf(
		`{"type":"tool","part":{"type":"tool","tool":%q,"state":{"status":%q,"message":%q}}}`,
		name, status, message)
}

func TestNormalizeModel(t *testing.T) {
	tests := []struct {
		name     string
		model    string
		fallback string
		want     string
	}{
		{name: "empty falls back", model: "", fallback: "opencode-go/subq-savant-1.4-free", want: "opencode-go/subq-savant-1.4-free"},
		{name: "whitespace falls back", model: "   ", fallback: "opencode-go/subq-savant-1.4-free", want: "opencode-go/subq-savant-1.4-free"},
		{name: "tab and newline falls back", model: "\t\n", fallback: "fallback", want: "fallback"},
		{name: "empty fallback stays empty", model: "", fallback: "", want: ""},
		{name: "bare id gains provider", model: "beam-contributor", fallback: "ignored", want: "opencode-go/beam-contributor"},
		{name: "bare id is trimmed", model: "  iceman-contributor-free  ", fallback: "ignored", want: "opencode-go/iceman-contributor-free"},
		{name: "qualified id passes through", model: "opencode/deepseek-v4.1-flash-free", fallback: "ignored", want: "opencode/deepseek-v4.1-flash-free"},
		{name: "qualified id is trimmed but kept", model: "  opencode-go/subq-savant-1.4-free ", fallback: "ignored", want: "opencode-go/subq-savant-1.4-free"},
		{name: "already prefixed passes through", model: "opencode-go/beam-contributor", fallback: "ignored", want: "opencode-go/beam-contributor"},
		{name: "multiple slashes pass through", model: "provider/group/model", fallback: "ignored", want: "provider/group/model"},
		{name: "slash-only id passes through", model: "/", fallback: "ignored", want: "/"},
		{name: "leading slash passes through", model: "/model", fallback: "ignored", want: "/model"},
		{name: "case is not rewritten", model: "Beam-Contributor", fallback: "ignored", want: "opencode-go/Beam-Contributor"},
		{name: "fallback is not normalized", model: "", fallback: "bare-fallback", want: "bare-fallback"},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			got := NormalizeModel(tt.model, tt.fallback)
			if got != tt.want {
				t.Errorf("NormalizeModel(%q, %q) = %q, want %q", tt.model, tt.fallback, got, tt.want)
			}
		})
	}
}

func TestBuildArgv(t *testing.T) {
	tests := []struct {
		name      string
		model     string
		prompt    string
		workdir   string
		sessionID string
		want      []string
	}{
		{
			name:   "bare run has no optional flags",
			model:  "opencode-go/beam-contributor",
			prompt: "fix the tests",
			want:   []string{"run", "--format", "json", "--model", "opencode-go/beam-contributor", "fix the tests"},
		},
		{
			name:    "workdir is inserted before the prompt",
			model:   "opencode-go/beam-contributor",
			prompt:  "fix the tests",
			workdir: "/tmp/project",
			want:    []string{"run", "--format", "json", "--model", "opencode-go/beam-contributor", "--dir", "/tmp/project", "fix the tests"},
		},
		{
			name:      "session id is inserted before the prompt",
			model:     "opencode/deepseek-v4.1-flash-free",
			prompt:    "continue",
			sessionID: "ses_123",
			want:      []string{"run", "--format", "json", "--model", "opencode/deepseek-v4.1-flash-free", "--continue", "ses_123", "continue"},
		},
		{
			name:      "workdir and session keep a deterministic order",
			model:     "opencode-go/subq-savant-1.4-free",
			prompt:    "do both",
			workdir:   "/work tree",
			sessionID: "ses_abc",
			want:      []string{"run", "--format", "json", "--model", "opencode-go/subq-savant-1.4-free", "--dir", "/work tree", "--continue", "ses_abc", "do both"},
		},
		{
			name:    "whitespace-only workdir is omitted",
			model:   "m/n",
			prompt:  "p",
			workdir: "   ",
			want:    []string{"run", "--format", "json", "--model", "m/n", "p"},
		},
		{
			name:      "whitespace-only session is omitted",
			model:     "m/n",
			prompt:    "p",
			sessionID: "\t",
			want:      []string{"run", "--format", "json", "--model", "m/n", "p"},
		},
		{
			name:    "workdir is kept verbatim including spaces",
			model:   "m/n",
			prompt:  "p",
			workdir: "  /a b  ",
			want:    []string{"run", "--format", "json", "--model", "m/n", "--dir", "  /a b  ", "p"},
		},
		{
			name:   "empty prompt is still the final argument",
			model:  "m/n",
			prompt: "",
			want:   []string{"run", "--format", "json", "--model", "m/n", ""},
		},
		{
			name:   "multiline prompt is preserved as one argument",
			model:  "m/n",
			prompt: "line one\nline two",
			want:   []string{"run", "--format", "json", "--model", "m/n", "line one\nline two"},
		},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			got := BuildArgv(tt.model, tt.prompt, tt.workdir, tt.sessionID)
			if !reflect.DeepEqual(got, tt.want) {
				t.Errorf("BuildArgv = %#v, want %#v", got, tt.want)
			}
		})
	}
}

func TestBuildArgvPromptIsAlwaysLast(t *testing.T) {
	cases := []struct {
		model     string
		prompt    string
		workdir   string
		sessionID string
	}{
		{"m/n", "prompt", "", ""},
		{"m/n", "prompt", "/dir", ""},
		{"m/n", "prompt", "", "ses"},
		{"m/n", "prompt", "/dir", "ses"},
	}
	for _, tc := range cases {
		argv := BuildArgv(tc.model, tc.prompt, tc.workdir, tc.sessionID)
		if argv[len(argv)-1] != tc.prompt {
			t.Errorf("BuildArgv(%q,%q,%q,%q) did not end with prompt: %#v",
				tc.model, tc.prompt, tc.workdir, tc.sessionID, argv)
		}
	}
}

func TestParseEventsWellFormed(t *testing.T) {
	stream := strings.Join([]string{
		`{"type":"step_start","part":{"type":"step-start"}}`,
		`{"type":"text","part":{"type":"text","text":"  first part  "}}`,
		`{"type":"text","part":{"type":"text","text":"second part"}}`,
		`{"type":"tool","part":{"type":"tool","tool":"read_file","state":{"status":"completed"}}}`,
		`{"type":"step_finish","part":{"type":"step-finish","cost":0.0012,"tokens":{"input":120,"output":30,"total":150},"modelID":"subq-savant-1.4-free","providerID":"opencode-go"}}`,
	}, "\n")
	run := parse(t, stream)

	if run.Text != "first part\nsecond part" {
		t.Errorf("Text = %q, want %q", run.Text, "first part\nsecond part")
	}
	if run.CostUSD != 0.0012 {
		t.Errorf("CostUSD = %v, want 0.0012", run.CostUSD)
	}
	if run.InputTokens != 120 || run.OutputTokens != 30 || run.TotalTokens != 150 {
		t.Errorf("tokens = (%d,%d,%d), want (120,30,150)",
			run.InputTokens, run.OutputTokens, run.TotalTokens)
	}
	if !reflect.DeepEqual(run.Tools, []string{"read_file"}) {
		t.Errorf("Tools = %#v, want [read_file]", run.Tools)
	}
	if !reflect.DeepEqual(run.ModelsUsed, []string{"opencode-go/subq-savant-1.4-free"}) {
		t.Errorf("ModelsUsed = %#v, want [opencode-go/subq-savant-1.4-free]", run.ModelsUsed)
	}
	if len(run.Denials) != 0 {
		t.Errorf("Denials = %#v, want none", run.Denials)
	}
}

func TestParseEventsMultipleStepFinishSums(t *testing.T) {
	stream := strings.Join([]string{
		`{"type":"step_finish","part":{"cost":0.1,"tokens":{"input":10,"output":5,"total":15}}}`,
		`{"type":"text","part":{"text":"middle"}}`,
		`{"type":"step_finish","part":{"cost":0.2,"tokens":{"input":20,"output":7,"total":27}}}`,
		`{"type":"step-finish","part":{"cost":0.3,"tokens":{"input":30,"output":9,"total":39}}}`,
	}, "\n")
	run := parse(t, stream)

	if run.CostUSD < 0.5999 || run.CostUSD > 0.6001 {
		t.Errorf("CostUSD = %v, want 0.6", run.CostUSD)
	}
	if run.InputTokens != 60 || run.OutputTokens != 21 || run.TotalTokens != 81 {
		t.Errorf("tokens = (%d,%d,%d), want (60,21,81)",
			run.InputTokens, run.OutputTokens, run.TotalTokens)
	}
	if run.Text != "middle" {
		t.Errorf("Text = %q, want middle", run.Text)
	}
}

func TestParseEventsMalformedLinesAreIgnored(t *testing.T) {
	stream := strings.Join([]string{
		`not json at all`,
		`{"type":"text","part":{"text":"ok"}}`,
		`[1,2,3]`,
		`42`,
		`"just a string"`,
		`null`,
		`true`,
		`{"type":"text","part":null}`,
		`{"type":"text"}`,
		`{"type":"text","part":{"text":42}}`,
		`{"type":"step_finish"}`,
		`{"type":"step_finish","part":{}}`,
		`{"type":"step_finish","part":{"tokens":"not an object"}}`,
		`{"type":"tool"}`,
		`{"type":"tool","part":{}}`,
		`{"unknown":"event"}`,
		`{"type":null,"part":{}}`,
		``,
		`   `,
		`{"type":"text","part":{"text":"after"}}`,
	}, "\n")
	run := parse(t, stream)

	if run.Text != "ok\nafter" {
		t.Errorf("Text = %q, want %q", run.Text, "ok\nafter")
	}
	if len(run.Tools) != 0 || len(run.Denials) != 0 {
		t.Errorf("unexpected tools/denials: %#v %#v", run.Tools, run.Denials)
	}
}

func TestParseEventsTextJoining(t *testing.T) {
	tests := []struct {
		name   string
		stream string
		want   string
	}{
		{
			name:   "texts are trimmed and joined",
			stream: `{"type":"text","part":{"text":"  a  "}}` + "\n" + `{"type":"text","part":{"text":" b "}}`,
			want:   "a\nb",
		},
		{
			name:   "empty text parts are skipped",
			stream: `{"type":"text","part":{"text":""}}` + "\n" + `{"type":"text","part":{"text":"keep"}}` + "\n" + `{"type":"text","part":{"text":"   "}}`,
			want:   "keep",
		},
		{
			name:   "internal whitespace is preserved",
			stream: `{"type":"text","part":{"text":"line one\nline two"}}`,
			want:   "line one\nline two",
		},
		{
			name:   "no text events leaves text empty",
			stream: `{"type":"step_finish","part":{"cost":1}}`,
			want:   "",
		},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			if got := parse(t, tt.stream).Text; got != tt.want {
				t.Errorf("Text = %q, want %q", got, tt.want)
			}
		})
	}
}

func TestParseEventsToolCompletion(t *testing.T) {
	tests := []struct {
		name   string
		stream string
		want   []string
	}{
		{
			name:   "completed tool is collected",
			stream: toolLine("read_file", "completed", ""),
			want:   []string{"read_file"},
		},
		{
			name:   "status is case and space insensitive",
			stream: toolLine("write_file", "  COMPLETED  ", ""),
			want:   []string{"write_file"},
		},
		{
			name:   "running tool is not collected",
			stream: toolLine("bash", "running", ""),
			want:   nil,
		},
		{
			name:   "pending tool is not collected",
			stream: toolLine("bash", "pending", ""),
			want:   nil,
		},
		{
			name:   "error tool is not collected",
			stream: toolLine("bash", "error", ""),
			want:   nil,
		},
		{
			name:   "missing status is not collected",
			stream: `{"type":"tool","part":{"tool":"bash"}}`,
			want:   nil,
		},
		{
			name:   "missing name is not collected",
			stream: `{"type":"tool","part":{"state":{"status":"completed"}}}`,
			want:   nil,
		},
		{
			name: "completed tools are deduplicated",
			stream: toolLine("read_file", "completed", "") + "\n" +
				toolLine("read_file", "completed", "") + "\n" +
				toolLine("bash", "completed", ""),
			want: []string{"read_file", "bash"},
		},
		{
			name:   "tool_use event type is supported",
			stream: `{"type":"tool_use","part":{"type":"tool","tool":"grep","state":{"status":"completed"}}}`,
			want:   []string{"grep"},
		},
		{
			name:   "part type supplies a missing event type",
			stream: `{"part":{"type":"tool_use","tool":"glob","state":{"status":"completed"}}}`,
			want:   []string{"glob"},
		},
		{
			name:   "top-level state is supported",
			stream: `{"type":"tool","part":{"tool":"edit"},"state":{"status":"completed"}}`,
			want:   []string{"edit"},
		},
		{
			name:   "top-level tool name is supported",
			stream: `{"type":"tool","tool":"task","part":{"state":{"status":"completed"}}}`,
			want:   []string{"task"},
		},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			got := parse(t, tt.stream).Tools
			if !reflect.DeepEqual(got, tt.want) {
				t.Errorf("Tools = %#v, want %#v", got, tt.want)
			}
		})
	}
}

func TestParseEventsDenials(t *testing.T) {
	tests := []struct {
		name        string
		status      string
		wantDenied  bool
		wantMessage string
	}{
		{name: "denied", status: "denied", wantDenied: true, wantMessage: "denied"},
		{name: "denied upper", status: "DENIED", wantDenied: true, wantMessage: "DENIED"},
		{name: "deny", status: "deny", wantDenied: true, wantMessage: "deny"},
		{name: "rejected", status: "rejected", wantDenied: true, wantMessage: "rejected"},
		{name: "permission_denied", status: "permission_denied", wantDenied: true, wantMessage: "permission_denied"},
		{name: "permission-denied", status: "permission-denied", wantDenied: true, wantMessage: "permission-denied"},
		{name: "permission denied with a space", status: "permission denied", wantDenied: true, wantMessage: "permission denied"},
		{name: "completed is never a denial", status: "completed", wantDenied: false},
		{name: "running is not a denial", status: "running", wantDenied: false},
		{name: "generic error is not a denial", status: "error", wantDenied: false},
		{name: "empty status is not a denial", status: "", wantDenied: false},
		{name: "denied in the middle of a word is not a marker", status: "undenied", wantDenied: false},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			run := parse(t, toolLine("bash", tt.status, ""))
			if tt.wantDenied {
				if len(run.Denials) != 1 {
					t.Fatalf("Denials = %#v, want exactly one", run.Denials)
				}
				if run.Denials[0].Tool != "bash" {
					t.Errorf("Denial tool = %q, want bash", run.Denials[0].Tool)
				}
				if run.Denials[0].Message != tt.wantMessage {
					t.Errorf("Denial message = %q, want %q", run.Denials[0].Message, tt.wantMessage)
				}
			} else if len(run.Denials) != 0 {
				t.Errorf("Denials = %#v, want none", run.Denials)
			}
		})
	}
}

func TestParseEventsDenialMessages(t *testing.T) {
	tests := []struct {
		name   string
		stream string
		want   string
	}{
		{
			name:   "state message wins",
			stream: toolLine("bash", "denied", "user rejected the tool"),
			want:   "user rejected the tool",
		},
		{
			name:   "error key supplies the message",
			stream: `{"type":"tool","part":{"tool":"bash","state":{"status":"denied","error":"permission denied by policy"}}}`,
			want:   "permission denied by policy",
		},
		{
			name:   "reason key supplies the message",
			stream: `{"type":"tool","part":{"tool":"bash","state":{"status":"rejected","reason":"outside the sandbox"}}}`,
			want:   "outside the sandbox",
		},
		{
			name:   "part-level message is used when state has none",
			stream: `{"type":"tool","part":{"tool":"bash","message":"part says no","state":{"status":"denied"}}}`,
			want:   "part says no",
		},
		{
			name:   "event-level message is the last fallback",
			stream: `{"type":"tool","part":{"tool":"bash","state":{"status":"denied"}},"message":"event says no"}`,
			want:   "event says no",
		},
		{
			name:   "message whitespace is trimmed",
			stream: toolLine("bash", "denied", "  spaced out  "),
			want:   "spaced out",
		},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			run := parse(t, tt.stream)
			if len(run.Denials) != 1 {
				t.Fatalf("Denials = %#v, want exactly one", run.Denials)
			}
			if got := run.Denials[0].Message; got != tt.want {
				t.Errorf("Denial message = %q, want %q", got, tt.want)
			}
		})
	}
}

func TestParseEventsDenialWithoutToolName(t *testing.T) {
	run := parse(t, `{"type":"tool","part":{"state":{"status":"denied","message":"no name"}}}`)
	if len(run.Denials) != 1 {
		t.Fatalf("Denials = %#v, want one", run.Denials)
	}
	if run.Denials[0].Tool != "" {
		t.Errorf("Denial tool = %q, want empty", run.Denials[0].Tool)
	}
	if run.Denials[0].Message != "no name" {
		t.Errorf("Denial message = %q, want %q", run.Denials[0].Message, "no name")
	}
}

func TestParseEventsMultipleDenialsPreserveOrder(t *testing.T) {
	stream := strings.Join([]string{
		toolLine("bash", "denied", "first"),
		toolLine("read_file", "rejected", "second"),
		toolLine("write_file", "permission_denied", "third"),
	}, "\n")
	run := parse(t, stream)
	want := []Denial{
		{Tool: "bash", Message: "first"},
		{Tool: "read_file", Message: "second"},
		{Tool: "write_file", Message: "third"},
	}
	if !reflect.DeepEqual(run.Denials, want) {
		t.Errorf("Denials = %#v, want %#v", run.Denials, want)
	}
}

func TestParseEventsTokenFields(t *testing.T) {
	tests := []struct {
		name      string
		tokens    string
		wantIn    int
		wantOut   int
		wantTotal int
	}{
		{name: "all fields", tokens: `{"input":1,"output":2,"total":3}`, wantIn: 1, wantOut: 2, wantTotal: 3},
		{name: "missing total does not infer it", tokens: `{"input":10,"output":5}`, wantIn: 10, wantOut: 5, wantTotal: 0},
		{name: "missing input and output", tokens: `{"total":9}`, wantTotal: 9},
		{name: "string numbers", tokens: `{"input":"4","output":"5","total":"9"}`, wantIn: 4, wantOut: 5, wantTotal: 9},
		{name: "non-numeric strings are zero", tokens: `{"input":"x","output":"y","total":"z"}`, wantIn: 0, wantOut: 0, wantTotal: 0},
		{name: "empty tokens object", tokens: `{}`},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			run := parse(t, `{"type":"step_finish","part":{"cost":0,"tokens":`+tt.tokens+`}}`)
			if run.InputTokens != tt.wantIn || run.OutputTokens != tt.wantOut || run.TotalTokens != tt.wantTotal {
				t.Errorf("tokens = (%d,%d,%d), want (%d,%d,%d)",
					run.InputTokens, run.OutputTokens, run.TotalTokens,
					tt.wantIn, tt.wantOut, tt.wantTotal)
			}
		})
	}
}

func TestParseEventsCostTypes(t *testing.T) {
	tests := []struct {
		name string
		cost string
		want float64
	}{
		{name: "float", cost: `0.25`, want: 0.25},
		{name: "integer", cost: `1`, want: 1},
		{name: "string float", cost: `"0.5"`, want: 0.5},
		{name: "string integer", cost: `"2"`, want: 2},
		{name: "invalid string is zero", cost: `"not-a-number"`, want: 0},
		{name: "null is zero", cost: `null`, want: 0},
		{name: "missing is zero", cost: ``, want: 0},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			line := `{"type":"step_finish","part":{"tokens":{"total":1}}}`
			if tt.cost != "" {
				line = `{"type":"step_finish","part":{"cost":` + tt.cost + `,"tokens":{"total":1}}}`
			}
			got := parse(t, line).CostUSD
			if got != tt.want {
				t.Errorf("CostUSD = %v, want %v", got, tt.want)
			}
		})
	}
}

func TestParseEventsStepFinishAlias(t *testing.T) {
	stream := strings.Join([]string{
		`{"type":"step_finish","part":{"cost":0.1,"tokens":{"input":1,"output":2,"total":3}}}`,
		`{"type":"step-finish","part":{"cost":0.2,"tokens":{"input":4,"output":5,"total":6}}}`,
	}, "\n")
	run := parse(t, stream)
	if run.CostUSD < 0.2999 || run.CostUSD > 0.3001 {
		t.Errorf("CostUSD = %v, want 0.3", run.CostUSD)
	}
	if run.InputTokens != 5 || run.OutputTokens != 7 || run.TotalTokens != 9 {
		t.Errorf("tokens = (%d,%d,%d), want (5,7,9)",
			run.InputTokens, run.OutputTokens, run.TotalTokens)
	}
}

func TestParseEventsUnknownTypesIgnored(t *testing.T) {
	stream := strings.Join([]string{
		`{"type":"step_start","part":{"cost":99,"tokens":{"total":99}}}`,
		`{"type":"reasoning","part":{"text":"thinking"}}`,
		`{"type":"error","part":{"message":"boom","text":"not assistant text"}}`,
		`{"type":"message","part":{"text":"not collected"}}`,
	}, "\n")
	run := parse(t, stream)
	if run.Text != "" || run.CostUSD != 0 || run.TotalTokens != 0 {
		t.Errorf("unknown types leaked into the run: %#v", run)
	}
}

func TestParseEventsEmptyInput(t *testing.T) {
	for _, input := range []string{"", "\n", "\n\n", "   ", "\t\n  \n"} {
		run, err := ParseEvents(strings.NewReader(input))
		if err != nil {
			t.Fatalf("ParseEvents(%q) error: %v", input, err)
		}
		if !reflect.DeepEqual(run, Run{}) {
			t.Errorf("ParseEvents(%q) = %#v, want zero Run", input, run)
		}
	}
}

func TestParseEventsNilReader(t *testing.T) {
	run, err := ParseEvents(nil)
	if err != nil {
		t.Fatalf("ParseEvents(nil) error: %v", err)
	}
	if !reflect.DeepEqual(run, Run{}) {
		t.Errorf("ParseEvents(nil) = %#v, want zero Run", run)
	}
}

func TestParseEventsModels(t *testing.T) {
	stream := strings.Join([]string{
		`{"type":"text","part":{"text":"a","modelID":"beam-contributor","providerID":"opencode-go"}}`,
		`{"type":"text","part":{"text":"b","modelID":"beam-contributor","providerID":"opencode-go"}}`,
		`{"type":"step_finish","part":{"cost":0,"model":"opencode/deepseek-v4.1-flash-free"}}`,
		`{"type":"step_finish","part":{"cost":0,"model_id":"bare-model"}}`,
		`{"type":"step_finish","part":{"cost":0,"model":"provider/group/model","providerID":"ignored"}}`,
		`{"type":"step_finish","part":{"cost":0,"providerID":"only-provider"}}`,
	}, "\n")
	want := []string{
		"opencode-go/beam-contributor",
		"opencode/deepseek-v4.1-flash-free",
		"bare-model",
		"provider/group/model",
	}
	if got := parse(t, stream).ModelsUsed; !reflect.DeepEqual(got, want) {
		t.Errorf("ModelsUsed = %#v, want %#v", got, want)
	}
}

func TestParseEventsModelFromEventLevel(t *testing.T) {
	stream := `{"type":"step_finish","model":"event/model","part":{"cost":0}}`
	if got := parse(t, stream).ModelsUsed; !reflect.DeepEqual(got, []string{"event/model"}) {
		t.Errorf("ModelsUsed = %#v, want [event/model]", got)
	}
}

func TestParseEventsProviderAndModelMerge(t *testing.T) {
	stream := `{"type":"step_finish","part":{"cost":0,"provider_id":"opencode-go","model_id":"iceman-contributor-free"}}`
	want := []string{"opencode-go/iceman-contributor-free"}
	if got := parse(t, stream).ModelsUsed; !reflect.DeepEqual(got, want) {
		t.Errorf("ModelsUsed = %#v, want %#v", got, want)
	}
}

func TestParseEventsNoTotalTokenInference(t *testing.T) {
	run := parse(t, `{"type":"step_finish","part":{"cost":0,"tokens":{"input":100,"output":50}}}`)
	if run.TotalTokens != 0 {
		t.Errorf("TotalTokens = %d, want 0 (never inferred)", run.TotalTokens)
	}
}

func TestParseEventsLongLine(t *testing.T) {
	long := strings.Repeat("x", 200000)
	stream := `{"type":"text","part":{"text":"` + long + `"}}`
	run := parse(t, stream)
	if len(run.Text) != len(long) {
		t.Errorf("Text length = %d, want %d", len(run.Text), len(long))
	}
}

type failingReader struct{}

func (failingReader) Read([]byte) (int, error) {
	return 0, errors.New("read exploded")
}

func TestParseEventsReaderError(t *testing.T) {
	run, err := ParseEvents(failingReader{})
	if err == nil {
		t.Fatal("ParseEvents returned nil error for a failing reader")
	}
	if !reflect.DeepEqual(run, Run{}) {
		t.Errorf("run = %#v, want zero Run", run)
	}
}

func TestSummarize(t *testing.T) {
	tests := []struct {
		name string
		run  Run
		want string
	}{
		{
			name: "zero run",
			run:  Run{},
			want: "models=none cost=$0.0000 tokens=0 (in=0 out=0) denials=0",
		},
		{
			name: "one model",
			run: Run{
				ModelsUsed:   []string{"opencode-go/beam-contributor"},
				CostUSD:      0.5,
				InputTokens:  10,
				OutputTokens: 5,
				TotalTokens:  15,
			},
			want: "models=opencode-go/beam-contributor cost=$0.5000 tokens=15 (in=10 out=5) denials=0",
		},
		{
			name: "several models and denials",
			run: Run{
				ModelsUsed:   []string{"a/one", "b/two"},
				CostUSD:      1.23456,
				InputTokens:  100,
				OutputTokens: 50,
				TotalTokens:  150,
				Denials: []Denial{
					{Tool: "bash", Message: "no"},
					{Tool: "edit", Message: "no"},
				},
			},
			want: "models=a/one,b/two cost=$1.2346 tokens=150 (in=100 out=50) denials=2",
		},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			if got := Summarize(tt.run); got != tt.want {
				t.Errorf("Summarize = %q, want %q", got, tt.want)
			}
		})
	}
}

func TestSummarizeCountsOnlyDenialRecords(t *testing.T) {
	run := parse(t, strings.Join([]string{
		toolLine("bash", "denied", "no"),
		toolLine("read_file", "completed", ""),
		toolLine("write_file", "rejected", "no"),
		toolLine("bash", "running", ""),
	}, "\n"))
	got := Summarize(run)
	if !strings.Contains(got, "denials=2") {
		t.Errorf("Summarize = %q, want denials=2", got)
	}
	if !strings.Contains(got, "tokens=0 (in=0 out=0)") {
		t.Errorf("Summarize = %q, want zero tokens", got)
	}
}

func TestParseEventsDenialAndCompletionAreIndependent(t *testing.T) {
	run := parse(t, strings.Join([]string{
		toolLine("bash", "completed", ""),
		toolLine("edit", "denied", "policy"),
	}, "\n"))
	if !reflect.DeepEqual(run.Tools, []string{"bash"}) {
		t.Errorf("Tools = %#v, want [bash]", run.Tools)
	}
	if len(run.Denials) != 1 || run.Denials[0].Tool != "edit" {
		t.Errorf("Denials = %#v, want one edit denial", run.Denials)
	}
}
