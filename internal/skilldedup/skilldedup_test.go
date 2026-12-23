package skilldedup

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
)

// writeSkill writes a skill file and returns its path and expected hash.
func writeSkill(t *testing.T, dir, name, body string) (string, string) {
	t.Helper()
	path := filepath.Join(dir, name)
	if err := os.WriteFile(path, []byte(body), 0o644); err != nil {
		t.Fatal(err)
	}
	hash := HashFile(path)
	if hash == "" {
		t.Fatalf("HashFile(%q) returned empty hash", path)
	}
	return path, hash
}

func TestRepeatViewReturnsStub(t *testing.T) {
	dir := t.TempDir()
	src, hash := writeSkill(t, dir, "SKILL.md", "# s\nstep one\n")
	var l Ledger
	l.Record("task-a", "demo", "", src, false)

	stub, ok := l.Check("task-a", "demo", "")
	if !ok {
		t.Fatal("repeat view of unchanged file must stub")
	}
	var parsed Stub
	if err := json.Unmarshal([]byte(stub), &parsed); err != nil {
		t.Fatalf("stub is not valid JSON: %v", err)
	}
	if !parsed.Success || !parsed.AlreadyLoaded || !parsed.Dedup || parsed.ContentReturned {
		t.Errorf("stub flags wrong: %+v", parsed)
	}
	if parsed.Status != "unchanged" || parsed.Name != "demo" || parsed.File != "SKILL.md" {
		t.Errorf("stub identity wrong: %+v", parsed)
	}
	if parsed.ContentHash != hash {
		t.Errorf("stub hash = %q, want %q", parsed.ContentHash, hash)
	}
	if !strings.Contains(parsed.Message, "reload=true") {
		t.Errorf("stub message must point at reload=true: %q", parsed.Message)
	}
	if strings.Contains(stub, "step one") {
		t.Error("stub must not carry the skill content")
	}
}

func TestChangedContentForcesFullLoad(t *testing.T) {
	dir := t.TempDir()
	src, _ := writeSkill(t, dir, "SKILL.md", "# s\nstep one\n")
	var l Ledger
	l.Record("task-a", "demo", "", src, false)

	if err := os.WriteFile(src, []byte("# s\nstep one\nstep two\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if _, ok := l.Check("task-a", "demo", ""); ok {
		t.Fatal("changed file must miss the ledger")
	}
	// The stale record was evicted; re-recording captures the new hash.
	l.Record("task-a", "demo", "", src, false)
	stub, ok := l.Check("task-a", "demo", "")
	if !ok {
		t.Fatal("re-recorded changed file must stub on the next repeat")
	}
	var parsed Stub
	if err := json.Unmarshal([]byte(stub), &parsed); err != nil {
		t.Fatal(err)
	}
	if parsed.ContentHash != HashFile(src) {
		t.Error("re-record must capture the new content hash")
	}
}

func TestMissingFileForcesFullLoad(t *testing.T) {
	dir := t.TempDir()
	src, _ := writeSkill(t, dir, "SKILL.md", "# s\n")
	var l Ledger
	l.Record("task-a", "demo", "", src, false)
	if err := os.Remove(src); err != nil {
		t.Fatal(err)
	}
	if _, ok := l.Check("task-a", "demo", ""); ok {
		t.Fatal("vanished file must miss the ledger")
	}
}

func TestDifferentTaskNeverSeesStub(t *testing.T) {
	dir := t.TempDir()
	src, _ := writeSkill(t, dir, "SKILL.md", "# s\n")
	var l Ledger
	l.Record("parent-task", "demo", "", src, false)
	// A delegated subagent runs under its own task id.
	if _, ok := l.Check("subagent-task", "demo", ""); ok {
		t.Fatal("another task must not see the parent's stub")
	}
	if _, ok := l.Check("", "demo", ""); ok {
		t.Fatal("empty task id must never stub")
	}
}

func TestDifferentFilePathNeverSeesStub(t *testing.T) {
	dir := t.TempDir()
	src, _ := writeSkill(t, dir, "SKILL.md", "# s\n")
	ref, _ := writeSkill(t, dir, "guide.md", "# guide\n")
	var l Ledger
	l.Record("task-a", "demo", "", src, false)
	if _, ok := l.Check("task-a", "demo", "references/guide.md"); ok {
		t.Fatal("main-file record must not stub a linked-file view")
	}
	l.Record("task-a", "demo", "references/guide.md", ref, false)
	if _, ok := l.Check("task-a", "demo", "references/guide.md"); !ok {
		t.Fatal("recorded linked-file view must stub its repeat")
	}
	if _, ok := l.Check("task-a", "demo", ""); !ok {
		t.Fatal("linked-file record must not evict the main-file record")
	}
}

func TestNameFormsCoalesce(t *testing.T) {
	dir := t.TempDir()
	src, _ := writeSkill(t, dir, "SKILL.md", "# s\n")
	var l Ledger
	l.Record("task-a", "demo", "", src, false)
	for _, form := range []string{"demo", "category/demo", "plugin:demo"} {
		if _, ok := l.Check("task-a", form, ""); !ok {
			t.Errorf("name form %q must coalesce with recorded %q", form, "demo")
		}
	}
	if _, ok := l.Check("task-a", "other", ""); ok {
		t.Error("unrelated skill name must not stub")
	}
}

func TestSetupNeededNeverRecorded(t *testing.T) {
	dir := t.TempDir()
	src, _ := writeSkill(t, dir, "SKILL.md", "# s\n")
	var l Ledger
	l.Record("task-a", "demo", "", src, true)
	if _, ok := l.Check("task-a", "demo", ""); ok {
		t.Fatal("setup-needed views must never enter the ledger")
	}
}

func TestResetDropsLedger(t *testing.T) {
	dir := t.TempDir()
	src, _ := writeSkill(t, dir, "SKILL.md", "# s\n")
	var l Ledger
	l.Record("task-a", "demo", "", src, false)
	l.Reset("task-a")
	if _, ok := l.Check("task-a", "demo", ""); ok {
		t.Fatal("reset must drop the task ledger (post-compaction full load)")
	}
	l.Record("task-a", "demo", "", src, false)
	l.Record("task-b", "demo", "", src, false)
	l.ResetAll()
	if _, ok := l.Check("task-b", "demo", ""); ok {
		t.Fatal("ResetAll must drop every task ledger")
	}
}

func TestFifoCap(t *testing.T) {
	dir := t.TempDir()
	src, _ := writeSkill(t, dir, "SKILL.md", "# s\n")
	var l Ledger
	for i := range Cap + 10 {
		l.Record("task-a", "skill-"+strconv.Itoa(i), "", src, false)
	}
	if _, ok := l.Check("task-a", "skill-0", ""); ok {
		t.Error("oldest record must be evicted past the cap")
	}
	if _, ok := l.Check("task-a", "skill-"+strconv.Itoa(Cap+9), ""); !ok {
		t.Error("newest record must survive eviction")
	}
	l.mu.Lock()
	got := len(l.tasks["task-a"])
	orderLen := len(l.order["task-a"])
	l.mu.Unlock()
	if got != Cap || orderLen != Cap {
		t.Errorf("ledger size = %d (order %d), want %d", got, orderLen, Cap)
	}
}

func TestReRecordDoesNotDuplicateOrderEntry(t *testing.T) {
	dir := t.TempDir()
	src, _ := writeSkill(t, dir, "SKILL.md", "# s\n")
	var l Ledger
	l.Record("task-a", "demo", "", src, false)
	l.Record("task-a", "demo", "", src, false)
	l.mu.Lock()
	orderLen := len(l.order["task-a"])
	l.mu.Unlock()
	if orderLen != 1 {
		t.Errorf("re-record must not append a duplicate order entry, got %d", orderLen)
	}
}
