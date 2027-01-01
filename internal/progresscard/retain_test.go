package progresscard

import (
	"encoding/json"
	"errors"
	"os/exec"
	"reflect"
	"strings"
	"testing"
)

func TestRetainProgressCard(t *testing.T) {
	python, err := exec.LookPath("python3")
	if errors.Is(err, exec.ErrNotFound) {
		t.Skip("python3 not installed")
	}
	if err != nil {
		t.Fatal(err)
	}

	const example = "Saving to long-term memory: your preference for short replies"
	// Change the private payload between saves. Only the public phrase should
	// determine whether the card folds two rows into a repeat.
	cmd := exec.CommandContext(t.Context(), python, "-Bs", "-c", `
import json, sys
from agent.display import describe_tool_call
from plugins.memory.hindsight import HindsightMemoryProvider

schemas = HindsightMemoryProvider().get_tool_schemas()
retain = next(s for s in schemas if s["name"] == "hindsight_retain")
field = retain["parameters"]["properties"]["description"]
rows = []
for i, description in enumerate([sys.argv[1], sys.argv[1], None]):
    args = dict(content=f"fact {i}", context=f"label {i}", tags=[f"tag {i}"])
    if description is not None:
        args["description"] = description
    rows.append(describe_tool_call(retain["name"], args))
print(json.dumps(dict(guidance=field["description"], rows=rows)))
`, example)
	cmd.Dir = "../.."
	home := t.TempDir()
	cmd.Env = []string{"HOME=" + home, "USERPROFILE=" + home, "HERMES_HOME=" + t.TempDir()}
	out, err := cmd.Output()
	if err != nil {
		var exit *exec.ExitError
		if errors.As(err, &exit) {
			t.Fatalf("%v: %s", err, exit.Stderr)
		}
		t.Fatal(err)
	}
	var result struct {
		Guidance string
		Rows     []string
	}
	if err := json.Unmarshal(out, &result); err != nil {
		t.Fatalf("%v: %s", err, out)
	}
	if !strings.Contains(result.Guidance, example) {
		t.Errorf("schema must teach the complete progress phrase: %q", result.Guidance)
	}
	turn := loadTable(t).newTurn(defaultLimit)
	for _, row := range result.Rows {
		turn.play(t, "row "+row)
	}
	turn.play(t, "flush")
	want := [][]string{{example + " (×2)", "Saving to long-term memory"}}
	if !reflect.DeepEqual(turn.card.Bubbles, want) {
		t.Errorf("card = %q, want %q", turn.card.Bubbles, want)
	}
}
