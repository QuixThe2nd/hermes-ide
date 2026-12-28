package renamememory

import (
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"regexp"
	"time"
)

// oldName matches the spellings the agent is asked to replace. Skills are
// copied only when they contain one, since the agent edits no others.
var oldName = regexp.MustCompile(`(?i)hermes[ _-]?ide\b`)

// maxSkillFile bounds the scan; anything larger is data, not instructions.
const maxSkillFile = 1 << 20

var skippedSkillDirs = map[string]bool{
	".git": true, ".hub": true, ".venv": true, "venv": true, "node_modules": true, "__pycache__": true,
}

// backUp copies the profile's memory folder, its SOUL.md and the skill files
// that mention the old name into a new owner-only folder, and returns it.
// Any failure means the agent must not run.
func backUp(home string, attempt int, now time.Time) (string, error) {
	root := filepath.Join(home, "backups", "mesmer_rename")
	if err := os.MkdirAll(root, 0o700); err != nil {
		return "", err
	}
	if err := os.Chmod(root, 0o700); err != nil {
		return "", err
	}
	dest := filepath.Join(root, fmt.Sprintf("%s-attempt-%d", now.UTC().Format("20060102T150405Z"), attempt))
	if err := os.Mkdir(dest, 0o700); err != nil {
		return "", err
	}
	always := func([]byte) bool { return true }
	return dest, errors.Join(
		copyFile(filepath.Join(home, "SOUL.md"), filepath.Join(dest, "SOUL.md"), always),
		copyTree(filepath.Join(home, "memories"), filepath.Join(dest, "memories"), nil, 0, always),
		copyTree(filepath.Join(home, "skills"), filepath.Join(dest, "skills"), skippedSkillDirs, maxSkillFile, oldName.Match),
	)
}

// copyTree copies the regular files under src that want accepts. The folder
// itself may be a symlink; symlinked folders inside it are not followed.
func copyTree(src, dest string, skip map[string]bool, maxSize int64, want func([]byte) bool) error {
	root, err := filepath.EvalSymlinks(src)
	if errors.Is(err, fs.ErrNotExist) {
		return nil
	}
	if err != nil {
		return err
	}
	return filepath.WalkDir(root, func(path string, d fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		if d.IsDir() {
			if skip[d.Name()] {
				return filepath.SkipDir
			}
			return nil
		}
		info, err := os.Stat(path)
		if errors.Is(err, fs.ErrNotExist) {
			return nil // dangling symlink: nothing to lose
		}
		if err != nil {
			return err
		}
		if !info.Mode().IsRegular() || (maxSize > 0 && info.Size() > maxSize) {
			return nil
		}
		rel, err := filepath.Rel(root, path)
		if err != nil {
			return err
		}
		return copyFile(path, filepath.Join(dest, rel), want)
	})
}

func copyFile(src, dest string, want func([]byte) bool) error {
	data, err := os.ReadFile(src)
	if errors.Is(err, fs.ErrNotExist) {
		return nil
	}
	if err != nil {
		return err
	}
	if !want(data) {
		return nil
	}
	if err := os.MkdirAll(filepath.Dir(dest), 0o700); err != nil {
		return err
	}
	return writePrivate(dest, data)
}
