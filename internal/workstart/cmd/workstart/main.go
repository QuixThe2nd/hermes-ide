// Command workstart is the production decision engine for the delegate_*
// work-start delivery-mode contract (internal/workstart).
// tools/workstart_bridge.py invokes decide, lane_outcome, goal_adopt,
// goal_hold and format; without arguments it replays one shared-table case
// (internal/workstart/testdata/workstart_cases.json) through the Go twin and
// prints the observable transcript as JSON — the parity contract test
// (tests/tools/test_workstart_go_contract.py) replays the SAME case through
// tools/async_delegation.py + tools/delegate_lane_tool.py and requires
// identical transcripts.
package main

import (
	"encoding/json"
	"fmt"
	"io"
	"os"

	"github.com/QuixThe2nd/hermes-ide/internal/workstart"
)

// runReplay reads one case JSON from r, replays it, and writes the
// transcript to w.
func runReplay(r io.Reader, w io.Writer) error {
	var c workstart.Case
	if err := json.NewDecoder(r).Decode(&c); err != nil {
		return fmt.Errorf("decode case: %w", err)
	}
	return writeJSON(w, workstart.Replay(c))
}

// runDecide answers the session's internal background default and the
// background-delivery gate in one invocation.
func runDecide(r io.Reader, w io.Writer) error {
	var req workstart.DecideRequest
	if err := json.NewDecoder(r).Decode(&req); err != nil {
		return fmt.Errorf("decode decide request: %w", err)
	}
	return writeJSON(w, workstart.Decide(req))
}

// runLaneOutcome maps a lane dispatch outcome to the mode, work_started flag
// and acceptance note the lane reports to the model.
func runLaneOutcome(r io.Reader, w io.Writer) error {
	var req workstart.LaneRequest
	if err := json.NewDecoder(r).Decode(&req); err != nil {
		return fmt.Errorf("decode lane request: %w", err)
	}
	return writeJSON(w, workstart.DecideLaneOutcome(req))
}

// runGoalAdopt picks the outstanding work a starting goal takes over.
func runGoalAdopt(r io.Reader, w io.Writer) error {
	var req workstart.GoalAdoptRequest
	if err := json.NewDecoder(r).Decode(&req); err != nil {
		return fmt.Errorf("decode goal adoption: %w", err)
	}
	adopted, err := workstart.DecideGoalAdoption(req)
	if err != nil {
		return err
	}
	return writeJSON(w, adopted)
}

func runGoalHold(r io.Reader, w io.Writer) error {
	var req workstart.GoalHoldRequest
	if err := json.NewDecoder(r).Decode(&req); err != nil {
		return fmt.Errorf("decode goal hold: %w", err)
	}
	plan, err := workstart.DecideGoalHold(req)
	if err != nil {
		return err
	}
	return writeJSON(w, plan)
}

// runFormat renders one owned user/model-visible string.
func runFormat(r io.Reader, w io.Writer) error {
	var req workstart.FormatRequest
	if err := json.NewDecoder(r).Decode(&req); err != nil {
		return fmt.Errorf("decode format request: %w", err)
	}
	text, err := workstart.Format(req)
	if err != nil {
		return err
	}
	return writeJSON(w, struct {
		Text string `json:"text"`
	}{Text: text})
}

func writeJSON(w io.Writer, v interface{}) error {
	out, err := json.Marshal(v)
	if err != nil {
		return fmt.Errorf("encode response: %w", err)
	}
	_, err = fmt.Fprintln(w, string(out))
	return err
}

func main() {
	command := "replay"
	if len(os.Args) > 1 {
		command = os.Args[1]
	}
	var err error
	switch command {
	case "replay":
		err = runReplay(os.Stdin, os.Stdout)
	case "decide":
		err = runDecide(os.Stdin, os.Stdout)
	case "lane_outcome":
		err = runLaneOutcome(os.Stdin, os.Stdout)
	case "goal_adopt":
		err = runGoalAdopt(os.Stdin, os.Stdout)
	case "goal_hold":
		err = runGoalHold(os.Stdin, os.Stdout)
	case "format":
		err = runFormat(os.Stdin, os.Stdout)
	default:
		err = fmt.Errorf("unknown command %q", command)
	}
	if err != nil {
		fmt.Fprintln(os.Stderr, "workstart:", err)
		os.Exit(2)
	}
}
