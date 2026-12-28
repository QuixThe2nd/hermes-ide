// Package servingtest gives the Go test suites the same real directories the
// Python contract test builds for the shared table.
package servingtest

import (
	"maps"
	"os"
	"path/filepath"
	"slices"
	"testing"
)

// LayOutHomes makes one note_eligibility input real under a temporary root:
// its links, its profiles root and its home. It returns the input with
// absolute paths. A null home stays null, the failed-lookup form.
func LayOutHomes(t testing.TB, input map[string]any) map[string]any {
	t.Helper()
	root := t.TempDir()
	links, _ := input["links"].(map[string]any)
	// Sorted, so a link exists before any path that runs through it.
	for _, link := range slices.Sorted(maps.Keys(links)) {
		target, _ := links[link].(string)
		Link(t, filepath.Join(root, link), filepath.Join(root, target))
	}
	laidOut := map[string]any{}
	for _, key := range []string{"profiles_root", "home"} {
		path, given := input[key].(string)
		if !given {
			continue
		}
		// Not filepath.Join, which would clean away the ".." a row is about.
		laidOut[key] = root + string(filepath.Separator) + path
		makeDir(t, filepath.Join(root, path))
	}
	return laidOut
}

// Link makes path a symlink to the directory target, creating the target and
// everything above path.
func Link(t testing.TB, path, target string) {
	t.Helper()
	makeDir(t, target)
	makeDir(t, filepath.Dir(path))
	if err := os.Symlink(target, path); err != nil {
		t.Fatal(err)
	}
}

func makeDir(t testing.TB, path string) {
	t.Helper()
	if err := os.MkdirAll(path, 0o755); err != nil {
		t.Fatal(err)
	}
}
