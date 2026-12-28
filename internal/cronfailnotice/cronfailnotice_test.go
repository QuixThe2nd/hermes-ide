package cronfailnotice

import (
	"encoding/json"
	"os"
	"testing"
)

// The shared contract table: the Python twin replays the same file through
// cmd/cronfailnotice (tests/cron/test_cron_failure_notice_go_contract.py), so
// any drift between the twins fails on both sides.
type tableCase struct {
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
	Want            struct {
		InnerModelNotFound   *bool   `json:"inner_model_not_found"`
		FallbackChainExhaust *bool   `json:"fallback_chain_exhausted"`
		WillRunAgain         *bool   `json:"will_run_again"`
		OwnerMention         *string `json:"owner_mention"`
		HTTPStatus           *int    `json:"http_status"`
		LeadingExc           *string `json:"leading_exc"`
		BackupPhrase         *string `json:"backup_phrase"`
		RerunLine            *string `json:"rerun_line"`
		Transient            *bool   `json:"transient"`
		Action               *string `json:"action"`
		Notice               *string `json:"notice"`
		GenericNotice        *string `json:"generic_notice"`
		ScriptTimeoutNotice  *string `json:"script_timeout_notice"`
		InactivityNotice     *string `json:"inactivity_notice"`
		BlockedConfigNotice  *string `json:"blocked_config_notice"`
	} `json:"want"`
}

func TestNoticeCasesTable(t *testing.T) {
	data, err := os.ReadFile("testdata/notice_cases.json")
	if err != nil {
		t.Fatalf("read contract table: %v", err)
	}
	var cases []tableCase
	if err := json.Unmarshal(data, &cases); err != nil {
		t.Fatalf("parse contract table: %v", err)
	}
	if len(cases) == 0 {
		t.Fatal("contract table is empty")
	}
	for _, c := range cases {
		t.Run(c.Name, func(t *testing.T) {
			willRunAgain := WillRunAgain(c.Kind, c.Times, c.Completed)
			chainExhausted := FallbackChainExhausted(c.Error)
			checkBool(t, "InnerModelNotFound", c.Want.InnerModelNotFound, InnerModelNotFound(c.Error))
			checkBool(t, "FallbackChainExhausted", c.Want.FallbackChainExhaust, chainExhausted)
			checkBool(t, "WillRunAgain", c.Want.WillRunAgain, willRunAgain)
			checkStr(t, "OwnerMention", c.Want.OwnerMention, OwnerMention(c.Platform, c.UserID))

			status, ok := HTTPStatusInText(c.Error)
			if c.Want.HTTPStatus != nil {
				if !ok || status != *c.Want.HTTPStatus {
					t.Errorf("HTTPStatusInText(%q) = %d, %v; want %d", c.Error, status, ok, *c.Want.HTTPStatus)
				}
			}
			checkStr(t, "LeadingExcType", c.Want.LeadingExc, LeadingExcType(c.Error))

			backupPhrase := BackupPhrase(chainExhausted, c.ChainConfigured)
			checkStr(t, "BackupPhrase", c.Want.BackupPhrase, backupPhrase)
			checkStr(t, "RerunLine", c.Want.RerunLine, RerunLine(c.JobID, willRunAgain))
			checkBool(t, "TransientReason", c.Want.Transient, TransientReason(c.Reason))
			checkStr(t, "ProviderFailureAction", c.Want.Action,
				ProviderFailureAction(c.Reason, c.JobID, "hermes login"))
			if c.Want.Notice != nil {
				got := ProviderFailureNotice(
					c.JobName, c.JobID, c.Reason, c.Cause, backupPhrase, willRunAgain, chainExhausted, "hermes login")
				if got != *c.Want.Notice {
					t.Errorf("ProviderFailureNotice = %q, want %q", got, *c.Want.Notice)
				}
			}
			checkStr(t, "GenericFailureNotice", c.Want.GenericNotice,
				GenericFailureNotice(c.Home, c.JobName, c.JobID, c.CleanedError))
			checkStr(t, "ScriptTimeoutNotice", c.Want.ScriptTimeoutNotice,
				ScriptTimeoutNotice(c.Home, c.JobName, c.JobID))
			checkStr(t, "InactivityNotice", c.Want.InactivityNotice,
				InactivityNotice(c.Home, c.JobName, c.JobID))
			checkStr(t, "BlockedConfigNotice", c.Want.BlockedConfigNotice,
				BlockedConfigNotice(c.JobName, c.BlockReason))
		})
	}
}

func checkBool(t *testing.T, field string, want *bool, got bool) {
	t.Helper()
	if want != nil && got != *want {
		t.Errorf("%s = %v, want %v", field, got, *want)
	}
}

func checkStr(t *testing.T, field string, want *string, got string) {
	t.Helper()
	if want != nil && got != *want {
		t.Errorf("%s = %q, want %q", field, got, *want)
	}
}
