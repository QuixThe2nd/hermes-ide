package promptrefine

import (
	"strings"
	"testing"
)

// flat collapses the prompt's line wrapping so assertions test the rules, not
// where the prose happens to wrap.
func flat(s string) string { return strings.Join(strings.Fields(s), " ") }

func TestBuildReframePromptKeepsInputVerbatim(t *testing.T) {
	input := "a retry layer that hides flaky vendor imports behind a queue"
	if !strings.Contains(BuildReframePrompt(input), input) {
		t.Fatalf("reframe prompt dropped the operator's description:\n%s", BuildReframePrompt(input))
	}
}

func TestBuildReframePromptEmptyInfersFromContext(t *testing.T) {
	for _, input := range []string{"", "   ", "\t\n"} {
		prompt := BuildReframePrompt(input)
		if !strings.Contains(prompt, "infer it from the current conversation context") {
			t.Fatalf("empty description did not reach the inference contract: %q", input)
		}
	}
}

func TestBuildReframePromptCarriesTheWalk(t *testing.T) {
	prompt := flat(BuildReframePrompt("a knowledge base for support replies"))
	for _, want := range []string{
		"Transform only",
		"Do not execute the task",
		"Do not edit files",
		"8 to 12 terms",
		"ranked by how much each would change what gets built",
		"Open every link and confirm",
		"Cut any citation you cannot confirm",
		"neighboring fields",
		"where the analogy breaks",
		"should care about",
		"Rewrite their description",
		"ONE fenced block",
	} {
		if !strings.Contains(prompt, want) {
			t.Errorf("reframe prompt missing %q", want)
		}
	}
	if strings.Index(prompt, "neighboring fields") > strings.Index(prompt, "Rewrite their description") {
		t.Error("the rewritten description must follow the borrowed field terms")
	}
}

func TestBuildSharpenPromptKeepsInputVerbatim(t *testing.T) {
	input := "review the migration plan for the billing database"
	if !strings.Contains(BuildSharpenPrompt(input), input) {
		t.Fatalf("sharpen prompt dropped the operator's prompt:\n%s", BuildSharpenPrompt(input))
	}
}

func TestBuildSharpenPromptEmptyInfersFromContext(t *testing.T) {
	if !strings.Contains(BuildSharpenPrompt("  "), "infer it from the current conversation context") {
		t.Fatal("empty prompt did not reach the inference contract")
	}
}

func TestBuildSharpenPromptAsksTheFourQuestions(t *testing.T) {
	prompt := flat(BuildSharpenPrompt("x"))
	for _, want := range []string{
		"Transform only",
		"deeper version of this task, not a bigger one",
		"what a top professional",
		"rawest material",
		"specific methods and tools",
		"would show the result is right",
		"prototype any choice an experiment can settle",
		"recommend an option based on what it observed",
		"preference choices",
	} {
		if !strings.Contains(prompt, want) {
			t.Errorf("sharpen prompt missing %q", want)
		}
	}
}

func TestBuildSPromptRunsReframeThenSharpen(t *testing.T) {
	input := "a queue that deduplicates inbound webhooks"
	prompt := flat(BuildSPrompt(input))
	if !strings.Contains(prompt, input) {
		t.Fatal("combined prompt dropped the operator's input")
	}
	reframe := strings.Index(prompt, "REFRAME")
	sharpen := strings.Index(prompt, "SHARPEN")
	if reframe < 0 || sharpen < 0 || reframe > sharpen {
		t.Fatalf("phases out of order (reframe=%d sharpen=%d)", reframe, sharpen)
	}
	if !strings.Contains(prompt, "REFRAMED description") {
		t.Error("phase 2 must sharpen the reframed description, not the original")
	}
	if !strings.Contains(prompt, "final sharpened prompt") {
		t.Error("the combined walk must end with the final sharpened prompt")
	}
}

func TestBuildSPromptEmptyInfersFromContext(t *testing.T) {
	prompt := BuildSPrompt("")
	if !strings.Contains(prompt, "infer it from the current conversation context") {
		t.Fatal("empty input did not reach the inference contract")
	}
	if !strings.Contains(prompt, "Transform only") {
		t.Fatal("combined prompt lost the transform-only contract")
	}
}

// Every builder shares the transform-only contract and the empty-input
// inference contract; a new command added to the family must inherit both.
func TestEveryBuilderSharesTheCommandContract(t *testing.T) {
	builders := map[string]func(string) string{
		"reframe": BuildReframePrompt,
		"sharpen": BuildSharpenPrompt,
		"s":       BuildSPrompt,
	}
	for name, build := range builders {
		prompt := flat(build(""))
		for _, want := range []string{
			"Transform only",
			"Do not execute the task",
			"Do not edit files",
			"ONE fenced block",
			"infer it from the current conversation context",
		} {
			if !strings.Contains(prompt, want) {
				t.Errorf("%s prompt missing %q", name, want)
			}
		}
	}
}

// Each prompt opens with its own command label, so a surface that shows the
// prompt (or a log line) names the command that produced it.
func TestBuildersAreLabelledWithTheirCommand(t *testing.T) {
	builders := map[string]func(string) string{
		"reframe": BuildReframePrompt,
		"sharpen": BuildSharpenPrompt,
		"s":       BuildSPrompt,
	}
	for name, build := range builders {
		if !strings.HasPrefix(build("x"), "[/"+name+" ") {
			t.Errorf("%s prompt does not open with its command label", name)
		}
	}
}

// The combined walk embeds both full walks, so it cannot silently drift into a
// shallow summary of them.
func TestBuildSPromptNestsBothWalks(t *testing.T) {
	prompt := flat(BuildSPrompt("x"))
	for _, want := range []string{
		"8 to 12 terms",
		"neighboring fields",
		"what a top professional",
		"rawest material",
		"prototype any choice an experiment can settle",
	} {
		if !strings.Contains(prompt, want) {
			t.Errorf("combined prompt missing the nested walk rule %q", want)
		}
	}
}

// Commands is the table a Go surface registers from: every entry must carry a
// builder that labels its prompt with that command's own name, so dispatch by
// name can never hand back another command's prompt.
func TestCommandsBuildTheirOwnLabelledPrompt(t *testing.T) {
	for _, cmd := range Commands() {
		if cmd.Name == "" || cmd.Build == nil {
			t.Fatalf("incomplete command entry: %+v", cmd)
		}
		if !strings.HasPrefix(cmd.Build("x"), "[/"+cmd.Name+" ") {
			t.Errorf("%s builds a prompt labelled for another command", cmd.Name)
		}
	}
}

// Resolve is what a dispatch site calls with whatever the operator typed.
func TestResolveAcceptsTypedSpellings(t *testing.T) {
	cases := []struct{ typed, want string }{
		{"reframe", "reframe"},
		{"/reframe", "reframe"},
		{"  Reframe  ", "reframe"},
		{"sharpen", "sharpen"},
		{"/SHARPEN", "sharpen"},
		{"s", "s"},
		{"reframe-sharpen", "s"},
		{"/reframe-sharpen", "s"},
	}
	for _, tc := range cases {
		cmd, ok := Resolve(tc.typed)
		if !ok {
			t.Errorf("Resolve(%q) = not found, want /%s", tc.typed, tc.want)
			continue
		}
		if cmd.Name != tc.want {
			t.Errorf("Resolve(%q) = /%s, want /%s", tc.typed, cmd.Name, tc.want)
		}
	}
}

// Commands this package does not build prompts for must stay unresolved: the
// caller keeps dispatching them itself.
func TestResolveRejectsCommandsOutsideTheFamily(t *testing.T) {
	for _, typed := range []string{"", "plan", "/learn", "reframe-sharpen-extra", "ss"} {
		if cmd, ok := Resolve(typed); ok {
			t.Errorf("Resolve(%q) = /%s, want not found", typed, cmd.Name)
		}
	}
}

// An alias is not a second command: it resolves to the entry that declares it,
// and no alias may shadow a canonical name.
func TestAliasesBelongToExactlyOneCommand(t *testing.T) {
	canonical := map[string]bool{}
	for _, cmd := range Commands() {
		if canonical[cmd.Name] {
			t.Fatalf("duplicate command %q", cmd.Name)
		}
		canonical[cmd.Name] = true
	}
	for _, cmd := range Commands() {
		if cmd.Alias == "" {
			continue
		}
		if canonical[cmd.Alias] {
			t.Errorf("alias %q shadows a canonical command name", cmd.Alias)
		}
		owner, ok := Resolve(cmd.Alias)
		if !ok || owner.Name != cmd.Name {
			t.Errorf("Resolve(%q) did not reach /%s", cmd.Alias, cmd.Name)
		}
	}
}

// Resolve hands back the registered builder, so every surface produces the same
// prompt for the same command.
func TestResolveReturnsTheRegisteredBuilder(t *testing.T) {
	const input = "a queue in front of a flaky vendor import"
	builders := map[string]func(string) string{
		"reframe": BuildReframePrompt,
		"sharpen": BuildSharpenPrompt,
		"s":       BuildSPrompt,
	}
	for name, want := range builders {
		cmd, ok := Resolve(name)
		if !ok {
			t.Fatalf("Resolve(%q) = not found", name)
		}
		if got := cmd.Build(input); got != want(input) {
			t.Errorf("%s resolved to a different builder", name)
		}
	}
}

// Commands returns a copy so a surface can sort or annotate its own view without
// changing what Resolve answers.
func TestCommandsReturnsACopy(t *testing.T) {
	first := Commands()
	first[0].Name = "mutated"
	first[0].Build = nil
	if got := Commands()[0].Name; got == "mutated" {
		t.Fatal("mutating Commands() corrupted the package table")
	}
	if _, ok := Resolve("mutated"); ok {
		t.Fatal("mutating Commands() registered a command")
	}
}
