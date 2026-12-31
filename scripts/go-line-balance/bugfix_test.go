package main

import (
	"bytes"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// grown returns existing's 20 lines plus n added ones.
func grown(n int) []byte {
	return append(existing(), lines(n, "fix")...)
}

// existing is the base content of a file that predates the change.
func existing() []byte { return lines(20, "keep") }

// bugfixRepo commits base files, applies change, and returns (repo, base sha).
func bugfixRepo(t *testing.T, change func(repo string)) (string, string) {
	t.Helper()
	repo := newRepo(t)
	for _, name := range []string{"agent/loop.py", "agent/other.py", "tests/agent/test_loop.py", "docs/notes.txt"} {
		writeFile(t, repo, name, existing())
	}
	base := commit(t, repo, "base")
	change(repo)
	commit(t, repo, "change")
	return repo, base
}

func checkApproved(t *testing.T, repo, base string, extra ...string) (int, string) {
	t.Helper()
	var stdout, stderr bytes.Buffer
	args := append([]string{"--repo", repo, "--base", base, "--python-bugfix-approved"}, extra...)
	code := run(args, &stdout, &stderr)
	return code, stdout.String() + stderr.String()
}

func move(t *testing.T, repo, from, to string) {
	t.Helper()
	if err := os.MkdirAll(filepath.Join(repo, filepath.Dir(to)), 0o755); err != nil {
		t.Fatal(err)
	}
	runGit(t, repo, "mv", from, to)
}

func TestApprovedPythonBugfix(t *testing.T) {
	cases := []struct {
		name     string
		change   func(t *testing.T, repo string)
		wantCode int
		wantOut  string
	}{
		{
			name: "small fix in existing source passes",
			change: func(t *testing.T, repo string) {
				writeFile(t, repo, "agent/loop.py", grown(5))
			},
			wantOut: "OK: approved python bug fix",
		},
		{
			name: "test-heavy fix passes because tests do not use the cap",
			change: func(t *testing.T, repo string) {
				writeFile(t, repo, "agent/loop.py", grown(10))
				writeFile(t, repo, "tests/agent/test_loop.py", grown(200))
				writeFile(t, repo, "tests/agent/test_loop_regression.py", lines(200, "t"))
			},
			wantOut: "python added outside tests/: 10\n",
		},
		{
			name: "exactly at the cap across files passes",
			change: func(t *testing.T, repo string) {
				writeFile(t, repo, "agent/loop.py", grown(30))
				writeFile(t, repo, "agent/other.py", grown(20))
			},
			wantOut: "python added outside tests/: 50\n",
		},
		{
			name: "one line over the cap across files fails",
			change: func(t *testing.T, repo string) {
				writeFile(t, repo, "agent/loop.py", grown(30))
				writeFile(t, repo, "agent/other.py", grown(21))
			},
			wantCode: 1,
			wantOut:  "51 production python lines added, limit 50",
		},
		{
			name: "go additions do not raise the cap",
			change: func(t *testing.T, repo string) {
				writeFile(t, repo, "agent/loop.py", grown(51))
				writeFile(t, repo, "agent/helper.go", lines(40, "g"))
			},
			wantCode: 1,
			wantOut:  "51 production python lines added, limit 50",
		},
		{
			name: "new source fails",
			change: func(t *testing.T, repo string) {
				writeFile(t, repo, "agent/feature.py", lines(3, "p"))
			},
			wantCode: 1,
			wantOut:  `new production python path "agent/feature.py"`,
		},
		{
			name: "empty new source fails",
			change: func(t *testing.T, repo string) {
				writeFile(t, repo, "agent/loop.py", grown(3))
				writeFile(t, repo, "agent/__init__.py", nil)
			},
			wantCode: 1,
			wantOut:  `new production python path "agent/__init__.py"`,
		},
		{
			name: "new source with a quoted name fails",
			change: func(t *testing.T, repo string) {
				writeFile(t, repo, "agent/café.py", lines(3, "p"))
			},
			wantCode: 1,
			wantOut:  `new production python path "agent/café.py"`,
		},
		{
			name: "nested tests directory is production",
			change: func(t *testing.T, repo string) {
				writeFile(t, repo, "agent/tests/helper.py", lines(3, "p"))
			},
			wantCode: 1,
			wantOut:  `new production python path "agent/tests/helper.py"`,
		},
		{
			name: "renamed source fails",
			change: func(t *testing.T, repo string) {
				move(t, repo, "agent/loop.py", "agent/turn.py")
				writeFile(t, repo, "agent/turn.py", grown(2))
			},
			wantCode: 1,
			wantOut:  `renamed production python path "agent/loop.py" -> "agent/turn.py"`,
		},
		{
			name: "test renamed into source fails",
			change: func(t *testing.T, repo string) {
				move(t, repo, "tests/agent/test_loop.py", "agent/turn.py")
				writeFile(t, repo, "agent/turn.py", grown(2))
			},
			wantCode: 1,
			wantOut:  `renamed production python path "tests/agent/test_loop.py" -> "agent/turn.py"`,
		},
		{
			name: "source renamed into tests fails",
			change: func(t *testing.T, repo string) {
				move(t, repo, "agent/loop.py", "tests/agent/loop.py")
				writeFile(t, repo, "tests/agent/loop.py", grown(2))
			},
			wantCode: 1,
			wantOut:  `renamed production python path "agent/loop.py" -> "tests/agent/loop.py"`,
		},
		{
			name: "non-python file renamed into source fails",
			change: func(t *testing.T, repo string) {
				move(t, repo, "docs/notes.txt", "agent/notes.py")
				writeFile(t, repo, "agent/notes.py", grown(2))
			},
			wantCode: 1,
			wantOut:  `renamed production python path "docs/notes.txt" -> "agent/notes.py"`,
		},
		{
			name: "source replaced by a symlink fails",
			change: func(t *testing.T, repo string) {
				if err := os.Remove(filepath.Join(repo, "agent/loop.py")); err != nil {
					t.Fatal(err)
				}
				if err := os.Symlink("other.py", filepath.Join(repo, "agent/loop.py")); err != nil {
					t.Fatal(err)
				}
				writeFile(t, repo, "agent/other.py", grown(3)) // keeps the net-deletion exemption out of play
			},
			wantCode: 1,
			wantOut:  `production python path "agent/loop.py" changed file type`,
		},
		{
			name: "source git cannot count fails",
			change: func(t *testing.T, repo string) {
				writeFile(t, repo, "agent/loop.py", grown(3))
				writeFile(t, repo, "agent/other.py", append(existing(), 0))
			},
			wantCode: 1,
			wantOut:  `binary production python path "agent/other.py"`,
		},
		{
			name: "balanced diff keeps the ordinary pass",
			change: func(t *testing.T, repo string) {
				writeFile(t, repo, "agent/feature.py", lines(60, "p"))
				writeFile(t, repo, "agent/feature.go", lines(60, "g"))
			},
			wantOut: "OK: go added lines (60) >= python added lines (60)",
		},
		{
			name: "net deletion keeps its own exemption",
			change: func(t *testing.T, repo string) {
				if err := os.Remove(filepath.Join(repo, "agent/loop.py")); err != nil {
					t.Fatal(err)
				}
				writeFile(t, repo, "agent/stub.py", lines(2, "p"))
			},
			wantOut: "net-deletion exemption",
		},
		{
			name: "exempt prefixes stay outside the cap and path rules",
			change: func(t *testing.T, repo string) {
				writeFile(t, repo, "agent/loop.py", grown(5))
				writeFile(t, repo, "plugins/omp_viewer/server.py", lines(80, "v"))
			},
			wantOut: "python added outside tests/: 5\n",
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			repo, base := bugfixRepo(t, func(repo string) { tc.change(t, repo) })
			code, out := checkApproved(t, repo, base)
			if code != tc.wantCode {
				t.Fatalf("exit = %d, want %d\n%s", code, tc.wantCode, out)
			}
			assertContains(t, out, tc.wantOut)
		})
	}
}

func TestUnapprovedPythonBugfixFails(t *testing.T) {
	repo, base := bugfixRepo(t, func(repo string) {
		writeFile(t, repo, "agent/loop.py", grown(5))
	})
	for _, args := range [][]string{nil, {"--python-bugfix-approved=false"}} {
		var stdout, stderr bytes.Buffer
		code := run(append([]string{"--repo", repo, "--base", base}, args...), &stdout, &stderr)
		if code != 1 {
			t.Fatalf("args %v: exit = %d, want 1\n%s%s", args, code, stdout.String(), stderr.String())
		}
		assertContains(t, stdout.String(), "FAIL: python added lines (5) exceed go added lines (0)")
		if strings.Contains(stdout.String(), "OK:") {
			t.Fatalf("unapproved fix reported OK:\n%s", stdout.String())
		}
	}
}

func TestJSONPythonBugfix(t *testing.T) {
	decode := func(t *testing.T, out string) jsonReport {
		t.Helper()
		var report jsonReport
		if err := json.Unmarshal([]byte(out), &report); err != nil {
			t.Fatalf("not a JSON report: %v\n%s", err, out)
		}
		return report
	}

	repo, base := bugfixRepo(t, func(repo string) {
		writeFile(t, repo, "agent/loop.py", grown(5))
		writeFile(t, repo, "tests/agent/test_loop.py", grown(30))
	})
	code, out := checkApproved(t, repo, base, "--json")
	report := decode(t, out)
	if code != 0 || report.Result != "ok" || !report.PythonBugfixException {
		t.Fatalf("exit = %d, report = %+v, want an ok exception", code, report)
	}
	if report.PythonAdded != 35 || report.PythonProductionAdded != 5 {
		t.Fatalf("added = %d total / %d production, want 35/5", report.PythonAdded, report.PythonProductionAdded)
	}

	repo, base = bugfixRepo(t, func(repo string) {
		writeFile(t, repo, "agent/feature.py", lines(51, "p"))
	})
	code, out = checkApproved(t, repo, base, "--json")
	report = decode(t, out)
	if code != 1 || report.Result != "fail" || report.PythonBugfixException {
		t.Fatalf("exit = %d, report = %+v, want a refused exception", code, report)
	}
	if len(report.PythonBugfixBlockers) != 2 {
		t.Fatalf("blockers = %q, want the new path and the cap", report.PythonBugfixBlockers)
	}
}
