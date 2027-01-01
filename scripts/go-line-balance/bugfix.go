package main

import (
	"fmt"
	"strings"
)

// maxBugfixLines caps the production Python an approved bug fix may add.
const maxBugfixLines = 50

// productionPython reports whether path is Python the approved bug-fix
// exception restricts: not under the root tests/ tree and not already outside
// the balance through exemptPrefixes.
func productionPython(path string) bool {
	return strings.HasSuffix(path, ".py") &&
		!strings.HasPrefix(path, "tests/") &&
		exemptPrefix(path) == ""
}

// addNameStatus records every structural reason the diff is not a fix to
// existing production Python. It reads `git diff --name-status -z` output:
// "status<NUL>path<NUL>", or "Rnn<NUL>old<NUL>new<NUL>" for a rename.
// Only in-place edits and deletions qualify.
func (c *lineCounts) addNameStatus(out string) error {
	fields := strings.Split(out, "\x00")
	for i := 0; i < len(fields) && fields[i] != ""; i++ {
		status := fields[i]
		width := 1
		if status[0] == 'R' {
			width = 2
		}
		if i+width >= len(fields) {
			return fmt.Errorf("truncated name-status record %q", status)
		}
		from, to := fields[i+1], fields[i+width]
		i += width
		if !productionPython(from) && !productionPython(to) {
			continue
		}
		switch status[0] {
		case 'M', 'D':
		case 'A':
			c.block("new production python path %q", to)
		case 'R':
			c.block("renamed production python path %q -> %q", from, to)
		case 'T':
			c.block("production python path %q changed file type", to)
		default:
			return fmt.Errorf("unexpected name-status %q for %q", status, to)
		}
	}
	return nil
}

func (c *lineCounts) block(format string, args ...any) {
	c.pathBlockers = append(c.pathBlockers, fmt.Sprintf(format, args...))
}

// bugfixBlockers returns why the diff is structurally too big or too new for
// the approved bug-fix exception; none means only approval is missing.
func (c lineCounts) bugfixBlockers() []string {
	if c.PythonProduction <= maxBugfixLines {
		return c.pathBlockers
	}
	return append(c.pathBlockers[:len(c.pathBlockers):len(c.pathBlockers)],
		fmt.Sprintf("%d production python lines added, limit %d", c.PythonProduction, maxBugfixLines))
}
