package goalcontract

import (
	"strings"
	"testing"
)

const template = "[Continuing]\nGoal: {goal}\n\nContract:\n{contract_block}\n\nKeep going."

func request(text string) Request {
	return Request{
		Text:      text,
		Template:  template,
		Fields:    []string{"Outcome", "Constraints", "Stop when"},
		Criterion: "- Extra 1: ",
		Drafted:   "drafted",
		Unknown:   "maybe drafted",
	}
}

func continuation(goal string, contract ...string) string {
	return strings.NewReplacer("{goal}", goal, "{contract_block}", strings.Join(contract, "\n")).Replace(template)
}

func TestReduce(t *testing.T) {
	cases := []struct {
		name, text, want string
	}{
		{
			"typed fields are kept word for word",
			continuation("move it", "- Constraints (typed): never  delete: /srv", "- Stop when (typed): a dump fails"),
			"[Continuing]\n- Constraints (typed): never  delete: /srv\n- Stop when (typed): a dump fails\nGoal: move it",
		},
		{
			"drafted fields are dropped",
			continuation("move it", "- Outcome (drafted): moved", "- Stop when (drafted): approval is needed"),
			"[Continuing]\nGoal: move it",
		},
		{
			"a mixed contract is split field by field",
			continuation("move it", "- Stop when (typed): a dump fails", "- Outcome (drafted): moved"),
			"[Continuing]\n- Stop when (typed): a dump fails\nGoal: move it",
		},
		{
			"an unmarked field is kept and marked",
			continuation("move it", "- Stop when: a dump fails", "- Outcome (maybe drafted): moved"),
			"[Continuing]\n- Stop when (maybe drafted): a dump fails\n- Outcome (maybe drafted): moved\nGoal: move it",
		},
		{
			"later lines of an old multi-line value stay with it",
			continuation("move it", "- Constraints: keep", "  the logs", "- Stop when: a dump fails"),
			"[Continuing]\n- Constraints (maybe drafted): keep\n  the logs\n- Stop when (maybe drafted): a dump fails\nGoal: move it",
		},
		{
			"a typed value that quotes a drafted field is the user's",
			continuation("move it", "- Constraints (typed): - Outcome (drafted): x"),
			"[Continuing]\n- Constraints (typed): - Outcome (drafted): x\nGoal: move it",
		},
		{
			"extra criteria are the user's, whatever they contain",
			continuation("move it", "- Outcome (drafted): moved", "- Extra 1: keep", "- Outcome (drafted): pasted", "- Extra 2: logs"),
			"[Continuing]\nGoal: move it\n- Extra 1: keep\n- Outcome (drafted): pasted\n- Extra 2: logs",
		},
		{
			"a goal can span lines",
			continuation("move it\n\n- Outcome (drafted): pasted", "- Outcome (drafted): moved"),
			"[Continuing]\nGoal: move it\n\n- Outcome (drafted): pasted",
		},
		{
			"surrounding text and each continuation are handled separately",
			"[Quix] first\n\n" + continuation("one", "- Outcome (drafted): x") + "\n\nthen\n\n" +
				continuation("two", "- Stop when (typed): y") + "\n\nlast",
			"[Quix] first\n\n[Continuing]\nGoal: one\n\nthen\n\n[Continuing]\n- Stop when (typed): y\nGoal: two\n\nlast",
		},
		{
			"a continuation without a contract is left alone",
			"[Continuing]\nGoal: one\n\nGo on.\n\n" + continuation("two", "- Outcome (drafted): x"),
			"[Continuing]\nGoal: one\n\nGo on.\n\n[Continuing]\nGoal: two",
		},
		{
			"text the user typed in the same wording is left alone",
			"Contract:\n- Stop when (drafted): never\n\nKeep going.",
			"Contract:\n- Stop when (drafted): never\n\nKeep going.",
		},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			got, err := Reduce(request(c.text))
			if err != nil {
				t.Fatal(err)
			}
			if got != c.want {
				t.Fatalf("got\n%s\nwant\n%s", got, c.want)
			}
			again, err := Reduce(request(got))
			if err != nil || again != got {
				t.Fatalf("a second compaction changed the text: %q (%v)", again, err)
			}
		})
	}
}

func TestReduceRejectsTemplateWithoutSlots(t *testing.T) {
	for _, bad := range []string{"", "Goal: {goal}", "{goal}\n{contract_block}", "Goal: {goal}\n{contract_block}"} {
		req := request("text")
		req.Template = bad
		if got, err := Reduce(req); err == nil {
			t.Errorf("template %q accepted, returned %q", bad, got)
		}
	}
}
