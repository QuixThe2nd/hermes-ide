package main

import (
	"bytes"
	"encoding/json"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

// gitEnv isolates the test git commands from host and user configuration
// and from any inherited GIT_DIR-class working-directory overrides (an
// empty-string value is an invalid path to git, so they must be removed).
func gitEnv() []string {
	drop := map[string]bool{
		"GIT_DIR":              true,
		"GIT_WORK_TREE":        true,
		"GIT_INDEX_FILE":       true,
		"GIT_OBJECT_DIRECTORY": true,
	}
	env := make([]string, 0, len(os.Environ())+3)
	for _, kv := range os.Environ() {
		if !drop[strings.SplitN(kv, "=", 2)[0]] {
			env = append(env, kv)
		}
	}
	return append(env,
		"GIT_CONFIG_GLOBAL=/dev/null",
		"GIT_CONFIG_NOSYSTEM=1",
		"GIT_CONFIG_SYSTEM=/dev/null",
	)
}

// runGit executes git in repo and fails the test on any git error.
func runGit(t *testing.T, repo string, args ...string) string {
	t.Helper()
	cmd := exec.Command("git", append([]string{"-C", repo}, args...)...)
	cmd.Env = gitEnv()
	var out bytes.Buffer
	cmd.Stdout = &out
	cmd.Stderr = &out
	if err := cmd.Run(); err != nil {
		t.Fatalf("git %v: %v\n%s", args, err, out.String())
	}
	return strings.TrimSpace(out.String())
}

// newRepo creates a real git repository on branch main with one root commit.
func newRepo(t *testing.T) string {
	t.Helper()
	repo := t.TempDir()
	runGit(t, repo, "init", "-q", "-b", "main")
	runGit(t, repo, "config", "user.email", "test@example.com")
	runGit(t, repo, "config", "user.name", "Test")
	runGit(t, repo, "commit", "-q", "--allow-empty", "-m", "root")
	return repo
}

func writeFile(t *testing.T, repo, name string, content []byte) {
	t.Helper()
	path := filepath.Join(repo, filepath.FromSlash(name))
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, content, 0o644); err != nil {
		t.Fatal(err)
	}
}

// lines returns n lines "prefix1".."prefixn"; lines(m) is a prefix of
// lines(n) for m < n, so shrinking a file yields a clean delete-only diff.
func lines(n int, prefix string) []byte {
	var b strings.Builder
	for i := 1; i <= n; i++ {
		fmt.Fprintf(&b, "%s%d\n", prefix, i)
	}
	return []byte(b.String())
}

// commit stages everything and returns the new HEAD sha.
func commit(t *testing.T, repo, msg string) string {
	t.Helper()
	runGit(t, repo, "add", "-A")
	runGit(t, repo, "commit", "-q", "--allow-empty", "-m", msg)
	return runGit(t, repo, "rev-parse", "HEAD")
}

// check runs the checker against explicit refs and returns
// (exit code, stdout, stderr).
func check(t *testing.T, repo, base, head string) (int, string, string) {
	t.Helper()
	var stdout, stderr bytes.Buffer
	code := run([]string{"--repo", repo, "--base", base, "--head", head}, &stdout, &stderr)
	return code, stdout.String(), stderr.String()
}

func assertContains(t *testing.T, out, want string) {
	t.Helper()
	if !strings.Contains(out, want) {
		t.Fatalf("output missing %q:\n%s", want, out)
	}
}

func TestPythonExceedsGoFails(t *testing.T) {
	repo := newRepo(t)
	base := commit(t, repo, "base")
	writeFile(t, repo, "app.py", lines(5, "p"))
	writeFile(t, repo, "app.go", lines(1, "g"))
	commit(t, repo, "add")

	code, out, _ := check(t, repo, base, "HEAD")
	if code != 1 {
		t.Fatalf("exit = %d, want 1\n%s", code, out)
	}
	assertContains(t, out, "python added lines: 5")
	assertContains(t, out, "go added lines: 1")
	assertContains(t, out, "python added lines (5) exceed go added lines (1)")
}

func TestEqualCountsPasses(t *testing.T) {
	repo := newRepo(t)
	base := commit(t, repo, "base")
	writeFile(t, repo, "a.py", lines(3, "p"))
	writeFile(t, repo, "a.go", lines(3, "g"))
	commit(t, repo, "add")

	code, out, _ := check(t, repo, base, "HEAD")
	if code != 0 {
		t.Fatalf("exit = %d, want 0\n%s", code, out)
	}
	assertContains(t, out, "python added lines: 3")
	assertContains(t, out, "go added lines: 3")
}

// checkJSON runs the checker with --json and returns (exit code, decoded
// report).
func checkJSON(t *testing.T, repo, base, head string) (int, jsonReport) {
	t.Helper()
	var stdout, stderr bytes.Buffer
	code := run([]string{"--repo", repo, "--base", base, "--head", head, "--json"}, &stdout, &stderr)
	var report jsonReport
	if err := json.Unmarshal(stdout.Bytes(), &report); err != nil {
		t.Fatalf("--json output is not a single JSON report: %v\n%s", err, stdout.String())
	}
	return code, report
}

func TestJSONViolation(t *testing.T) {
	repo := newRepo(t)
	base := commit(t, repo, "base")
	writeFile(t, repo, "app.py", lines(5, "p"))
	writeFile(t, repo, "app.go", lines(1, "g"))
	commit(t, repo, "add")

	code, report := checkJSON(t, repo, base, "HEAD")
	if code != 1 {
		t.Fatalf("exit = %d, want 1", code)
	}
	if report.PythonAdded != 5 || report.GoAdded != 1 {
		t.Fatalf("counts = python %d / go %d, want 5/1", report.PythonAdded, report.GoAdded)
	}
	if report.Result != "fail" {
		t.Fatalf("result = %q, want %q", report.Result, "fail")
	}
	if report.NetDeletionExemption {
		t.Fatal("net_deletion_exemption must be false for an additions-only diff")
	}
	if report.Base == "" || report.Head == "" {
		t.Fatal("report must carry the resolved base/head refs")
	}
}

func TestJSONBalanced(t *testing.T) {
	repo := newRepo(t)
	base := commit(t, repo, "base")
	writeFile(t, repo, "a.py", lines(3, "p"))
	writeFile(t, repo, "a.go", lines(3, "g"))
	commit(t, repo, "add")

	code, report := checkJSON(t, repo, base, "HEAD")
	if code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if report.Result != "ok" {
		t.Fatalf("result = %q, want %q", report.Result, "ok")
	}
}

// TestJSONNetDeletionExemption pins that the exemption surfaces in the
// machine-readable report, not only in the prose lines.
func TestJSONNetDeletionExemption(t *testing.T) {
	repo := newRepo(t)
	writeFile(t, repo, "big.py", lines(100, "p"))
	base := commit(t, repo, "base")
	if err := os.Remove(filepath.Join(repo, "big.py")); err != nil {
		t.Fatal(err)
	}
	writeFile(t, repo, "new.py", lines(5, "n"))
	commit(t, repo, "replace")

	code, report := checkJSON(t, repo, base, "HEAD")
	if code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if !report.NetDeletionExemption {
		t.Fatal("net_deletion_exemption must be true when deletions dominate >= 10x")
	}
	if report.Result != "ok" {
		t.Fatalf("result = %q, want %q", report.Result, "ok")
	}
}

// TestJSONOmitsExemptFieldsWhenNoExemptPath pins that exempt_* keys stay
// absent (omitempty) when the diff touches no exempt prefix, matching the
// text output's no-visibility-line behavior.
func TestJSONOmitsExemptFieldsWhenNoExemptPath(t *testing.T) {
	repo := newRepo(t)
	base := commit(t, repo, "base")
	writeFile(t, repo, "a.go", lines(2, "g"))
	commit(t, repo, "add")

	var stdout bytes.Buffer
	code := run([]string{"--repo", repo, "--base", base, "--head", "HEAD", "--json"}, &stdout, &bytes.Buffer{})
	if code != 0 {
		t.Fatalf("exit = %d, want 0", code)
	}
	if bytes.Contains(stdout.Bytes(), []byte("exempt_")) {
		t.Fatalf("exempt_* keys must be omitted without an exempt path:\n%s", stdout.String())
	}
}

func TestGoExceedsPythonPasses(t *testing.T) {
	repo := newRepo(t)
	base := commit(t, repo, "base")
	writeFile(t, repo, "a.py", lines(2, "p"))
	writeFile(t, repo, "a.go", lines(7, "g"))
	commit(t, repo, "add")

	code, out, _ := check(t, repo, base, "HEAD")
	if code != 0 {
		t.Fatalf("exit = %d, want 0\n%s", code, out)
	}
	assertContains(t, out, "python added lines: 2")
	assertContains(t, out, "go added lines: 7")
}

func TestPythonOnlyAdditionFails(t *testing.T) {
	repo := newRepo(t)
	base := commit(t, repo, "base")
	writeFile(t, repo, "x.py", lines(4, "p"))
	commit(t, repo, "add python")

	code, out, _ := check(t, repo, base, "HEAD")
	if code != 1 {
		t.Fatalf("exit = %d, want 1\n%s", code, out)
	}
	assertContains(t, out, "python added lines: 4")
	assertContains(t, out, "go added lines: 0")
}

func TestGoOnlyAdditionPasses(t *testing.T) {
	repo := newRepo(t)
	base := commit(t, repo, "base")
	writeFile(t, repo, "x.go", lines(4, "g"))
	commit(t, repo, "add go")

	code, out, _ := check(t, repo, base, "HEAD")
	if code != 0 {
		t.Fatalf("exit = %d, want 0\n%s", code, out)
	}
	assertContains(t, out, "python added lines: 0")
	assertContains(t, out, "go added lines: 4")
}

func TestDeletionsDoNotOffsetAdditions(t *testing.T) {
	repo := newRepo(t)
	writeFile(t, repo, "big.py", lines(10, "p"))
	writeFile(t, repo, "big.go", lines(10, "g"))
	base := commit(t, repo, "base")
	if err := os.Remove(filepath.Join(repo, "big.go")); err != nil {
		t.Fatal(err)
	}
	writeFile(t, repo, "big.py", lines(8, "p")) // pure deletions
	writeFile(t, repo, "small.py", lines(2, "s"))
	commit(t, repo, "shrink")

	// 10 deleted Go lines and 2 deleted Python lines must not reduce or
	// offset the counts: python=2 added, go=0 added, so the check fails.
	code, out, _ := check(t, repo, base, "HEAD")
	if code != 1 {
		t.Fatalf("exit = %d, want 1\n%s", code, out)
	}
	assertContains(t, out, "python added lines: 2")
	assertContains(t, out, "go added lines: 0")
}

// TestNetPythonDeletionExemptionPasses pins the single exemption: a diff
// that deletes at least 10x more Python than it adds passes even when
// Python additions exceed Go additions.
func TestNetPythonDeletionExemptionPasses(t *testing.T) {
	repo := newRepo(t)
	writeFile(t, repo, "big.py", lines(100, "p"))
	base := commit(t, repo, "base")
	if err := os.Remove(filepath.Join(repo, "big.py")); err != nil {
		t.Fatal(err)
	}
	writeFile(t, repo, "new.py", lines(5, "n"))
	commit(t, repo, "replace")

	// 100 deleted >= 10x 5 added, so the exemption applies: exit 0.
	code, out, _ := check(t, repo, base, "HEAD")
	if code != 0 {
		t.Fatalf("exit = %d, want 0\n%s", code, out)
	}
	assertContains(t, out, "python added lines: 5")
	assertContains(t, out, "python deleted lines: 100")
	assertContains(t, out, "go added lines: 0")
	assertContains(t, out, "net-deletion exemption: python deleted >= 10x added")
}

// TestNetPythonDeletionBelowFactorFails pins the exemption boundary: a
// dominant-but-under-10x deletion does not rescue an over-quota diff.
func TestNetPythonDeletionBelowFactorFails(t *testing.T) {
	repo := newRepo(t)
	writeFile(t, repo, "big.py", lines(100, "p"))
	base := commit(t, repo, "base")
	if err := os.Remove(filepath.Join(repo, "big.py")); err != nil {
		t.Fatal(err)
	}
	writeFile(t, repo, "new.py", lines(20, "n"))
	commit(t, repo, "replace")

	// 100 deleted < 10x 20 added, so the normal rule fails the diff.
	code, out, _ := check(t, repo, base, "HEAD")
	if code != 1 {
		t.Fatalf("exit = %d, want 1\n%s", code, out)
	}
	assertContains(t, out, "python added lines: 20")
	assertContains(t, out, "python deleted lines: 100")
	if strings.Contains(out, "net-deletion exemption") {
		t.Fatalf("unexpected exemption line:\n%s", out)
	}
}

// TestNetPythonDeletionExactBoundaryPasses pins the >= comparison: exactly
// 10x deleted per added line (30 deleted, 3 added) passes.
func TestNetPythonDeletionExactBoundaryPasses(t *testing.T) {
	repo := newRepo(t)
	writeFile(t, repo, "big.py", lines(30, "p"))
	base := commit(t, repo, "base")
	if err := os.Remove(filepath.Join(repo, "big.py")); err != nil {
		t.Fatal(err)
	}
	writeFile(t, repo, "new.py", lines(3, "n"))
	commit(t, repo, "replace")

	code, out, _ := check(t, repo, base, "HEAD")
	if code != 0 {
		t.Fatalf("exit = %d, want 0\n%s", code, out)
	}
	assertContains(t, out, "python deleted lines: 30")
	assertContains(t, out, "net-deletion exemption: python deleted >= 10x added")
}

// TestPurePythonDeletionShowsNoExemption pins that a zero-addition diff
// passes via the normal rule (0 <= 0) without an exemption line: the
// exemption only engages when Python added lines exist to dominate.
func TestPurePythonDeletionShowsNoExemption(t *testing.T) {
	repo := newRepo(t)
	writeFile(t, repo, "gone.py", lines(5, "p"))
	base := commit(t, repo, "base")
	if err := os.Remove(filepath.Join(repo, "gone.py")); err != nil {
		t.Fatal(err)
	}
	commit(t, repo, "remove")

	code, out, _ := check(t, repo, base, "HEAD")
	if code != 0 {
		t.Fatalf("exit = %d, want 0\n%s", code, out)
	}
	assertContains(t, out, "python added lines: 0")
	assertContains(t, out, "python deleted lines: 5")
	assertContains(t, out, "OK: go added lines (0) >= python added lines (0)")
	if strings.Contains(out, "net-deletion exemption") {
		t.Fatalf("unexpected exemption line:\n%s", out)
	}
}

func TestMixedFileCountsOnlyAddedLines(t *testing.T) {
	repo := newRepo(t)
	writeFile(t, repo, "m.py", []byte("a\nb\nc\n"))
	base := commit(t, repo, "base")
	writeFile(t, repo, "m.py", []byte("a\nc\nd\ne\n")) // +2 -1
	writeFile(t, repo, "m.go", []byte("f\ng\n"))       // +2
	commit(t, repo, "mixed")

	// The removed line must not be netted out: python=2 (not 1), go=2.
	code, out, _ := check(t, repo, base, "HEAD")
	if code != 0 {
		t.Fatalf("exit = %d, want 0\n%s", code, out)
	}
	assertContains(t, out, "python added lines: 2")
	assertContains(t, out, "go added lines: 2")
}

func TestBinaryDiffIgnored(t *testing.T) {
	repo := newRepo(t)
	base := commit(t, repo, "base")
	writeFile(t, repo, "blob.bin", []byte{0x00, 0x01, 0x02, 0x00})
	writeFile(t, repo, "looks-like.py", []byte("x = 1\n\x00binary\n")) // NUL => binary
	commit(t, repo, "binaries")

	code, out, _ := check(t, repo, base, "HEAD")
	if code != 0 {
		t.Fatalf("exit = %d, want 0\n%s", code, out)
	}
	assertContains(t, out, "python added lines: 0")
	assertContains(t, out, "go added lines: 0")
}

func TestNoChangesPasses(t *testing.T) {
	repo := newRepo(t)
	base := commit(t, repo, "base")
	runGit(t, repo, "commit", "-q", "--allow-empty", "-m", "empty")

	code, out, _ := check(t, repo, base, "HEAD")
	if code != 0 {
		t.Fatalf("exit = %d, want 0\n%s", code, out)
	}
	assertContains(t, out, "python added lines: 0")
	assertContains(t, out, "go added lines: 0")
}

// TestMergeBaseNotBaseTip pins the base semantics: the diff starts at the
// merge-base of base and head, not at the base ref's tip. "MAINLINE" is
// added by both sides; only a merge-base diff counts it as a head addition.
func TestMergeBaseNotBaseTip(t *testing.T) {
	repo := newRepo(t)
	writeFile(t, repo, "shared.py", []byte("base1\nbase2\n"))
	commit(t, repo, "base")

	runGit(t, repo, "checkout", "-q", "-b", "feature")
	writeFile(t, repo, "shared.py", []byte("base1\nbase2\nMAINLINE\nFEAT\n"))
	commit(t, repo, "feature adds MAINLINE and FEAT")

	runGit(t, repo, "checkout", "-q", "main")
	writeFile(t, repo, "shared.py", []byte("base1\nbase2\nMAINLINE\n"))
	commit(t, repo, "main also adds MAINLINE")

	code, out, _ := check(t, repo, "main", "feature")
	if code != 1 {
		t.Fatalf("exit = %d, want 1\n%s", code, out)
	}
	// Merge-base diff: +MAINLINE +FEAT = 2. A naive base-tip diff would
	// see MAINLINE already on main and count only FEAT = 1.
	assertContains(t, out, "python added lines: 2")
}

func TestRenameCountsOnlyAddedLines(t *testing.T) {
	repo := newRepo(t)
	writeFile(t, repo, "old.py", lines(3, "keep"))
	base := commit(t, repo, "base")
	runGit(t, repo, "mv", "old.py", "new.py")
	writeFile(t, repo, "new.py", append(lines(3, "keep"), []byte("extra1\nextra2\n")...))
	commit(t, repo, "rename with additions")

	// The 3 moved lines are not additions; only extra1/extra2 count, and
	// they still classify as Python on the post-image path.
	code, out, _ := check(t, repo, base, "HEAD")
	if code != 1 {
		t.Fatalf("exit = %d, want 1\n%s", code, out)
	}
	assertContains(t, out, "python added lines: 2")
}

func TestInvalidRepoExits2(t *testing.T) {
	code, _, stderr := check(t, t.TempDir(), "HEAD", "HEAD")
	if code != 2 {
		t.Fatalf("exit = %d, want 2\n%s", code, stderr)
	}
	if stderr == "" {
		t.Fatal("expected an error message on stderr")
	}
}

func TestUnresolvableRefExits2(t *testing.T) {
	repo := newRepo(t)
	commit(t, repo, "base")
	code, _, stderr := check(t, repo, "no-such-ref", "HEAD")
	if code != 2 {
		t.Fatalf("exit = %d, want 2\n%s", code, stderr)
	}
}

func TestUnknownFlagExits2(t *testing.T) {
	var stdout, stderr bytes.Buffer
	if code := run([]string{"--nope"}, &stdout, &stderr); code != 2 {
		t.Fatalf("exit = %d, want 2\n%s", code, stderr.String())
	}
}

// TestUnusualPathsAreCounted pins that paths git would C-quote or render
// ambiguously still classify by their real suffix.
func TestUnusualPathsAreCounted(t *testing.T) {
	for _, name := range []string{"café.py", "tab\there.py", `quo"te.py`, "a => b.py", "dir/{x => y}/z.py"} {
		t.Run(name, func(t *testing.T) {
			repo := newRepo(t)
			base := commit(t, repo, "base")
			writeFile(t, repo, name, lines(4, "p"))
			commit(t, repo, "add")

			code, out, _ := check(t, repo, base, "HEAD")
			if code != 1 {
				t.Fatalf("exit = %d, want 1\n%s", code, out)
			}
			assertContains(t, out, "python added lines: 4")
		})
	}
}

// TestRenameClassifiesByNewPath pins that a rename's additions count for the
// language of the post-image path, whichever directory level moved.
func TestRenameClassifiesByNewPath(t *testing.T) {
	cases := []struct {
		name, from, to, want string
	}{
		{"suffix change", "old.py", "new.go", "go added lines: 2"},
		{"directory change", "a/x.py", "b/x.py", "python added lines: 2"},
		{"new subdirectory", "a/x.py", "a/sub/x.py", "python added lines: 2"},
		{"non-ascii target", "x.txt", "é.py", "python added lines: 2"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			repo := newRepo(t)
			writeFile(t, repo, tc.from, lines(20, "keep"))
			base := commit(t, repo, "base")
			if err := os.Remove(filepath.Join(repo, filepath.FromSlash(tc.from))); err != nil {
				t.Fatal(err)
			}
			writeFile(t, repo, tc.to, append(lines(20, "keep"), []byte("extra1\nextra2\n")...))
			commit(t, repo, "rename")

			_, out, _ := check(t, repo, base, "HEAD")
			assertContains(t, out, tc.want)
		})
	}
}

// TestExemptPrefixes pins the path-exemption contract: files under
// exemptPrefixes are excluded from the Python/Go totals, the exclusion
// is reported, and everything else stays gated exactly as before.
// Each case builds a real repo: baseFiles are committed at the base,
// then remove deletes paths and headFiles are written and committed.
func TestExemptPrefixes(t *testing.T) {
	cases := []struct {
		name      string
		baseFiles map[string][]byte
		remove    []string
		headFiles map[string][]byte
		wantCode  int
		wantOut   []string
	}{
		{
			name: "exempt plugin python passes with zero go lines",
			headFiles: map[string][]byte{
				"plugins/omp_viewer/server.py": lines(40, "p"),
			},
			wantCode: 0,
			wantOut: []string{
				"python added lines: 0",
				"excluded (exempt): 40 lines across 1 files (prefixes: plugins/omp_viewer/)",
				"OK:",
			},
		},
		{
			name: "exempt additions do not rescue non-exempt over-quota python",
			headFiles: map[string][]byte{
				"plugins/claude_viewer/server.py":       lines(30, "v"),
				"tests/plugins/claude_viewer/test_s.py": lines(10, "t"),
				"tools/check.py":                        lines(5, "p"),
				"tools/check.go":                        lines(1, "g"),
			},
			wantCode: 1,
			wantOut: []string{
				"python added lines: 5",
				"go added lines: 1",
				"excluded (exempt): 40 lines across 2 files (prefixes: plugins/claude_viewer/, tests/plugins/claude_viewer/)",
				"python added lines (5) exceed go added lines (1)",
			},
		},
		{
			name: "mixed exempt and non-exempt within quota passes",
			headFiles: map[string][]byte{
				"plugins/omp_viewer/server.py": lines(9, "v"),
				"tools/check.py":               lines(3, "p"),
				"tools/check.go":               lines(3, "g"),
			},
			wantCode: 0,
			wantOut: []string{
				"python added lines: 3",
				"go added lines: 3",
				"excluded (exempt): 9 lines across 1 files (prefixes: plugins/omp_viewer/)",
			},
		},
		{
			name: "net-deletion exemption still applies alongside exempt paths",
			baseFiles: map[string][]byte{
				"legacy.py": lines(20, "l"),
			},
			remove: []string{"legacy.py"},
			headFiles: map[string][]byte{
				"plugins/omp_viewer/server.py": lines(50, "v"),
				"tools/stub.py":                lines(2, "p"),
			},
			wantCode: 0,
			wantOut: []string{
				"python added lines: 2",
				"python deleted lines: 20",
				"excluded (exempt): 50 lines across 1 files (prefixes: plugins/omp_viewer/)",
				"net-deletion exemption",
			},
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			repo := newRepo(t)
			for name, content := range tc.baseFiles {
				writeFile(t, repo, name, content)
			}
			base := commit(t, repo, "base")
			for _, name := range tc.remove {
				if err := os.Remove(filepath.Join(repo, filepath.FromSlash(name))); err != nil {
					t.Fatal(err)
				}
			}
			for name, content := range tc.headFiles {
				writeFile(t, repo, name, content)
			}
			commit(t, repo, "change")

			code, out, _ := check(t, repo, base, "HEAD")
			if code != tc.wantCode {
				t.Fatalf("exit = %d, want %d\n%s", code, tc.wantCode, out)
			}
			for _, want := range tc.wantOut {
				assertContains(t, out, want)
			}
		})
	}
}

// TestNonExemptDiffPrintsNoExemptionLine pins that the visibility line
// only fires when an exempt path is actually in the diff.
func TestNonExemptDiffPrintsNoExemptionLine(t *testing.T) {
	repo := newRepo(t)
	base := commit(t, repo, "base")
	writeFile(t, repo, "a.go", lines(2, "g"))
	commit(t, repo, "add go")

	code, out, _ := check(t, repo, base, "HEAD")
	if code != 0 {
		t.Fatalf("exit = %d, want 0\n%s", code, out)
	}
	if strings.Contains(out, "excluded (exempt)") {
		t.Fatalf("unexpected exemption line in output:\n%s", out)
	}
}
