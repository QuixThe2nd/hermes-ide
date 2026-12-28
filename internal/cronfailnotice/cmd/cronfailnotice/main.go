// Command cronfailnotice replays the shared notice-decision table
// (internal/cronfailnotice/testdata/notice_cases.json, read from stdin) through
// the Go twin and prints the outputs as JSON, so the Python contract test can
// pin identical behaviour across both twins.
package main

import (
	"encoding/json"
	"fmt"
	"io"
	"os"

	cfn "github.com/QuixThe2nd/hermes-ide/internal/cronfailnotice"
)

// Case mirrors one row of testdata/notice_cases.json. Fields absent from the
// JSON take their zero value, which is also what the Python twin sees for a
// missing key ("", nil, 0, false).
type Case struct {
	Name            string `json:"name"`
	Error           string `json:"error"`
	Kind            string `json:"kind"`
	Times           *int   `json:"times"`
	Completed       int    `json:"completed"`
	Platform        string `json:"platform"`
	UserID          string `json:"user_id"`
	ChainConfigured bool   `json:"chain_configured"`
	JobID           string `json:"job_id"`
	JobName         string `json:"job_name"`
	Reason          string `json:"reason"`
	Cause           string `json:"cause"`
	Home            string `json:"home"`
	CleanedError    string `json:"cleaned_error"`
	BlockReason     string `json:"block_reason"`
}

// Output is the Go twin's answer for one case; the Python contract test
// compares the wanted fields against the Python twin's answer.
type Output struct {
	InnerModelNotFound   bool   `json:"inner_model_not_found"`
	FallbackChainExhaust bool   `json:"fallback_chain_exhausted"`
	WillRunAgain         bool   `json:"will_run_again"`
	OwnerMention         string `json:"owner_mention"`
	HTTPStatus           *int   `json:"http_status"`
	LeadingExc           string `json:"leading_exc"`
	BackupPhrase         string `json:"backup_phrase"`
	RerunLine            string `json:"rerun_line"`
	Transient            bool   `json:"transient"`
	Action               string `json:"action"`
	Notice               string `json:"notice"`
	GenericNotice        string `json:"generic_notice"`
	ScriptTimeoutNotice  string `json:"script_timeout_notice"`
	InactivityNotice     string `json:"inactivity_notice"`
	BlockedConfigNotice  string `json:"blocked_config_notice"`
}

func main() {
	data, err := io.ReadAll(os.Stdin)
	if err != nil {
		fmt.Fprintln(os.Stderr, "cronfailnotice: reading stdin:", err)
		os.Exit(1)
	}
	var cases []Case
	if err := json.Unmarshal(data, &cases); err != nil {
		fmt.Fprintln(os.Stderr, "cronfailnotice: parsing cases:", err)
		os.Exit(1)
	}
	outputs := make([]Output, len(cases))
	for i, c := range cases {
		willRunAgain := cfn.WillRunAgain(c.Kind, c.Times, c.Completed)
		chainExhausted := cfn.FallbackChainExhausted(c.Error)
		status, ok := cfn.HTTPStatusInText(c.Error)
		out := Output{
			InnerModelNotFound:   cfn.InnerModelNotFound(c.Error),
			FallbackChainExhaust: chainExhausted,
			WillRunAgain:         willRunAgain,
			OwnerMention:         cfn.OwnerMention(c.Platform, c.UserID),
			LeadingExc:           cfn.LeadingExcType(c.Error),
			BackupPhrase:         cfn.BackupPhrase(chainExhausted, c.ChainConfigured),
			RerunLine:            cfn.RerunLine(c.JobID, willRunAgain),
			Transient:            cfn.TransientReason(c.Reason),
			Action:               cfn.ProviderFailureAction(c.Reason, c.JobID, "hermes login"),
			GenericNotice:        cfn.GenericFailureNotice(c.Home, c.JobName, c.JobID, c.CleanedError),
			ScriptTimeoutNotice:  cfn.ScriptTimeoutNotice(c.Home, c.JobName, c.JobID),
			InactivityNotice:     cfn.InactivityNotice(c.Home, c.JobName, c.JobID),
			BlockedConfigNotice:  cfn.BlockedConfigNotice(c.JobName, c.BlockReason),
		}
		if ok {
			out.HTTPStatus = &status
		}
		if c.Cause != "" {
			out.Notice = cfn.ProviderFailureNotice(
				c.JobName, c.JobID, c.Reason, c.Cause, out.BackupPhrase, willRunAgain, chainExhausted, "hermes login")
		}
		outputs[i] = out
	}
	if err := json.NewEncoder(os.Stdout).Encode(outputs); err != nil {
		fmt.Fprintln(os.Stderr, "cronfailnotice: writing outputs:", err)
		os.Exit(1)
	}
}
