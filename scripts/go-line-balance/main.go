// Command go-line-balance enforces the repo's Go-over-Python growth
// policy: a diff may not add more Python lines than Go lines.
//
// It counts lines added between the merge-base of a base ref and a head
// ref, classifies them by path suffix (.py / .go), and fails when Python
// additions exceed Go additions. Added lines only — deletions never
// offset additions — and binary diffs are ignored.
//
// Path exemptions: files under exemptPrefixes are excluded from the
// counts entirely. Bundled viewer plugins (claude_viewer, omp_viewer)
// are self-contained web-UI features whose value is proportional to
// shipping them to all users in-tree, default-on, with repo update
// support; their servers are interpreted Python mirroring each other
// 1:1, and rewriting one in Go only to satisfy a line counter would
// fork the two viewers' code paths and add a Go build toolchain
// requirement for a feature that runs fine interpreted. The exemption
// list is the narrow escape hatch: each entry is a deliberate
// maintainer decision made in a PR, visible in the diff and in
// `git blame` of this file — never a blanket plugins/ wildcard.
//
// One further exemption: a diff whose Python deleted lines are at
// least 10x its Python added lines passes even when additions exceed
// Go additions. Removal and cleanup PRs can leave a few dedented
// lines that git counts as additions; when deletions dominate by an
// order of magnitude, the change is still net-removal and is not
// blocked.
//
// Exit codes:
//
//	0  go added lines >= python added lines, or net-deletion exemption
//	   (python deleted lines >= 10x python added lines)
//	1  python added lines > go added lines
//	2  git or input error
//
// --json replaces the text summary with a single-line JSON report
// (refs, per-language counts, exemption visibility, result "ok"/"fail")
// so CI can gate on a field instead of scraping the prose; exit codes
// are unchanged.
package main

import (
	"bytes"
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"io"
	"os"
	"os/exec"
	"strconv"
	"strings"
)

const (
	exitBalanced      = 0
	exitViolation     = 1
	exitError         = 2
	netDeletionFactor = 10
)

// exemptPrefixes lists path prefixes excluded from the balance counts.
// Each entry is a reviewed maintainer decision (see the package doc):
// add one only in its own PR, scoped as narrowly as possible — never a
// blanket plugins/ wildcard.
var exemptPrefixes = []string{
	"plugins/claude_viewer/",
	"plugins/omp_viewer/",
	"tests/plugins/claude_viewer/",
	"tests/plugins/omp_viewer/",
}

// exemptPrefix returns the exempt prefix covering path, or "".
func exemptPrefix(path string) string {
	for _, p := range exemptPrefixes {
		if strings.HasPrefix(path, p) {
			return p
		}
	}
	return ""
}

func main() {
	os.Exit(run(os.Args[1:], os.Stdout, os.Stderr))
}

// run parses args, evaluates the diff, and returns the process exit code.
func run(argv []string, stdout, stderr io.Writer) int {
	fs := flag.NewFlagSet("go-line-balance", flag.ContinueOnError)
	fs.SetOutput(stderr)
	repo := fs.String("repo", ".", "path to the git repository")
	base := fs.String("base", "", "base ref; the diff starts at its merge-base with head (default: origin's default branch)")
	head := fs.String("head", "HEAD", "head ref of the change")
	jsonOut := fs.Bool("json", false, "emit a machine-readable JSON report instead of the text summary")
	if err := fs.Parse(argv); err != nil {
		return exitError
	}

	counts, err := countAddedLines(context.Background(), *repo, *base, *head)
	if err != nil {
		fmt.Fprintf(stderr, "go-line-balance: %v\n", err)
		return exitError
	}

	netDeletion := counts.Python > counts.Go && counts.netPythonDeletion()
	violation := counts.Python > counts.Go && !netDeletion

	if *jsonOut {
		report := jsonReport{
			Base:                 counts.Base,
			Head:                 counts.Head,
			PythonAdded:          counts.Python,
			PythonDeleted:        counts.PythonDeleted,
			GoAdded:              counts.Go,
			NetDeletionExemption: netDeletion,
			Result:               "ok",
		}
		if counts.ExemptFiles > 0 {
			report.ExemptFiles = counts.ExemptFiles
			report.ExemptLines = counts.ExemptLines
			report.ExemptPrefixes = counts.matchedExemptPrefixes()
		}
		if violation {
			report.Result = "fail"
		}
		if err := json.NewEncoder(stdout).Encode(report); err != nil {
			fmt.Fprintf(stderr, "go-line-balance: encoding JSON report: %v\n", err)
			return exitError
		}
	} else {
		fmt.Fprintf(stdout, "base: %s\n", counts.Base)
		fmt.Fprintf(stdout, "head: %s\n", counts.Head)
		fmt.Fprintf(stdout, "python added lines: %d\n", counts.Python)
		fmt.Fprintf(stdout, "python deleted lines: %d\n", counts.PythonDeleted)
		fmt.Fprintf(stdout, "go added lines: %d\n", counts.Go)
		if counts.ExemptFiles > 0 {
			fmt.Fprintf(stdout, "excluded (exempt): %d lines across %d files (prefixes: %s)\n",
				counts.ExemptLines, counts.ExemptFiles, strings.Join(counts.matchedExemptPrefixes(), ", "))
		}
		if netDeletion {
			fmt.Fprintf(stdout, "net-deletion exemption: python deleted >= %dx added\n", netDeletionFactor)
			fmt.Fprintf(stdout, "OK: python deleted lines (%d) >= %d x python added lines (%d)\n",
				counts.PythonDeleted, netDeletionFactor, counts.Python)
		} else if violation {
			fmt.Fprintf(stdout, "FAIL: python added lines (%d) exceed go added lines (%d)\n",
				counts.Python, counts.Go)
		} else {
			fmt.Fprintf(stdout, "OK: go added lines (%d) >= python added lines (%d)\n",
				counts.Go, counts.Python)
		}
	}

	switch {
	case netDeletion:
		return exitBalanced
	case violation:
		return exitViolation
	default:
		return exitBalanced
	}
}

// jsonReport is the --json output shape. Exempt* fields are omitted when no
// exempt path appeared in the diff, mirroring the text output's visibility
// line.
type jsonReport struct {
	Base                 string   `json:"base"`
	Head                 string   `json:"head"`
	PythonAdded          int      `json:"python_added"`
	PythonDeleted        int      `json:"python_deleted"`
	GoAdded              int      `json:"go_added"`
	ExemptFiles          int      `json:"exempt_files,omitempty"`
	ExemptLines          int      `json:"exempt_lines,omitempty"`
	ExemptPrefixes       []string `json:"exempt_prefixes,omitempty"`
	NetDeletionExemption bool     `json:"net_deletion_exemption"`
	Result               string   `json:"result"` // "ok" or "fail"
}

// lineCounts holds the resolved refs and added-line totals of one diff.
type lineCounts struct {
	Base          string
	Head          string
	Python        int
	PythonDeleted int
	Go            int

	// ExemptFiles/ExemptLines count files under exemptPrefixes whose
	// added lines were excluded from the Python/Go totals; hit tracks
	// which prefixes fired, for the visibility line.
	ExemptFiles int
	ExemptLines int
	hit         map[string]bool
}

// matchedExemptPrefixes returns the exempt prefixes that excluded at
// least one file, in exemptPrefixes order.
func (c lineCounts) matchedExemptPrefixes() []string {
	var out []string
	for _, p := range exemptPrefixes {
		if c.hit[p] {
			out = append(out, p)
		}
	}
	return out
}

// netPythonDeletion reports whether the diff removes at least 10 Python
// lines for every Python line it adds — a net Python deletion.
func (c lineCounts) netPythonDeletion() bool {
	return c.Python > 0 && c.PythonDeleted >= netDeletionFactor*c.Python
}

func countAddedLines(ctx context.Context, repo, base, head string) (lineCounts, error) {
	if base == "" {
		var err error
		base, err = defaultBaseRef(ctx, repo)
		if err != nil {
			return lineCounts{}, err
		}
	}
	headSha, err := resolveCommit(ctx, repo, head)
	if err != nil {
		return lineCounts{}, err
	}
	baseSha, err := resolveCommit(ctx, repo, base)
	if err != nil {
		return lineCounts{}, err
	}
	mergeBase, err := gitOut(ctx, repo, "merge-base", baseSha, headSha)
	if err != nil {
		return lineCounts{}, fmt.Errorf("no merge-base between %s and %s: %w", base, head, err)
	}
	numstat, err := gitOut(ctx, repo, "diff", "--numstat", "-z", "--find-renames", mergeBase, headSha)
	if err != nil {
		return lineCounts{}, err
	}
	counts := lineCounts{Base: mergeBase, Head: headSha}
	if err := counts.addNumstat(numstat); err != nil {
		return lineCounts{}, err
	}
	return counts, nil
}

// addNumstat accumulates `git diff --numstat -z` output. Each record is
// "added<TAB>deleted<TAB>path<NUL>", or for a rename
// "added<TAB>deleted<TAB><NUL>old<NUL>new<NUL>"; binary files render both
// counts as "-". -z is required: without it git C-quotes unusual paths, so a
// non-ASCII .py file would end in `.py"` and escape the count.
func (c *lineCounts) addNumstat(out string) error {
	records := strings.Split(out, "\x00")
	for i := 0; i < len(records) && records[i] != ""; i++ {
		record := records[i]
		fields := strings.SplitN(record, "\t", 3)
		if len(fields) != 3 {
			return fmt.Errorf("unexpected numstat record %q", record)
		}
		path := fields[2]
		if path == "" { // rename: the old and new paths follow
			if i+2 >= len(records) {
				return fmt.Errorf("truncated numstat rename record %q", record)
			}
			path = records[i+2]
			i += 2
		}
		if fields[0] == "-" {
			continue // binary diff
		}
		n, err := strconv.Atoi(fields[0])
		if err != nil {
			return fmt.Errorf("unexpected numstat record %q", record)
		}
		d, err := strconv.Atoi(fields[1])
		if err != nil {
			return fmt.Errorf("unexpected numstat record %q", record)
		}
		if prefix := exemptPrefix(path); prefix != "" {
			c.ExemptFiles++
			c.ExemptLines += n
			if c.hit == nil {
				c.hit = map[string]bool{}
			}
			c.hit[prefix] = true
			continue
		}
		switch {
		case strings.HasSuffix(path, ".py"):
			c.Python += n
			c.PythonDeleted += d
		case strings.HasSuffix(path, ".go"):
			c.Go += n
		}
	}
	return nil
}

// defaultBaseRef picks the ref the diff is taken against when --base is
// omitted: origin's checked-out default branch, else origin/main.
func defaultBaseRef(ctx context.Context, repo string) (string, error) {
	if ref, err := gitOut(ctx, repo, "symbolic-ref", "--short", "refs/remotes/origin/HEAD"); err == nil && ref != "" {
		return ref, nil
	}
	if _, err := gitOut(ctx, repo, "rev-parse", "--verify", "--quiet", "origin/main^{commit}"); err == nil {
		return "origin/main", nil
	}
	return "", fmt.Errorf("no --base given and no origin default branch (origin/HEAD or origin/main) in %s", repo)
}

func resolveCommit(ctx context.Context, repo, ref string) (string, error) {
	sha, err := gitOut(ctx, repo, "rev-parse", "--verify", ref+"^{commit}")
	if err != nil {
		return "", fmt.Errorf("cannot resolve ref %q: %w", ref, err)
	}
	return sha, nil
}

func gitOut(ctx context.Context, repo string, args ...string) (string, error) {
	cmd := exec.CommandContext(ctx, "git", append([]string{"-C", repo}, args...)...)
	var stdout, stderr bytes.Buffer
	cmd.Stdout = &stdout
	cmd.Stderr = &stderr
	if err := cmd.Run(); err != nil {
		msg := strings.TrimSpace(stderr.String())
		if msg == "" {
			msg = err.Error()
		}
		return "", fmt.Errorf("git %s: %s", strings.Join(args, " "), msg)
	}
	return strings.TrimSpace(stdout.String()), nil
}
