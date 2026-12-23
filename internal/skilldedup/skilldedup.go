// Package skilldedup is the Go twin of tools/skills_tool_dedup.py — the
// skill_view repeat-view dedup ledger. A repeat skill_view of an UNCHANGED
// skill file within one task (conversation/session) returns a short stub
// instead of the full content, because the earlier tool result already
// carries the content verbatim and mutating past context would break prompt
// caching. The ledger is keyed by task id, so subagents, other sessions, and
// other profiles never see a stub for something they did not load. It is
// reset on context compression, which replaces content with prune markers,
// and when the gateway closes a failed turn whose tool rows were dropped
// from the transcript.
// Production Python never calls this package; deployments carry no Go
// toolchain. It exists so the ledger rules (sha256 change detection, name
// coalescing, FIFO cap, stub shape) are pinned by an independent
// implementation whose tests run in CI. See internal/retrybackoff and
// internal/rootmodules for the same pattern.
package skilldedup

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"os"
	"strings"
	"sync"
)

// Cap mirrors _SKILL_VIEW_DEDUP_CAP in tools/skills_tool_dedup.py: per-task
// FIFO eviction bound so a long session cannot grow the ledger unboundedly.
const Cap = 200

// StubMessage mirrors _SKILL_VIEW_DEDUP_MESSAGE.
const StubMessage = "Skill content unchanged since it was loaded earlier in this " +
	"conversation — the earlier skill_view result is still current and " +
	"complete. Call skill_view again with reload=true to fetch the full " +
	"content (e.g. you cannot find the earlier result, or it was lost to " +
	"context compression — after compression a plain call returns the full " +
	"content again)."

// fingerprint is the change-detection record: the file served and the sha256
// of its bytes at serve time.
type fingerprint struct {
	source string
	hash   string
}

// ledgerKey is (resolved skill name, file_path); file_path is "" for SKILL.md.
type ledgerKey struct {
	name string
	file string
}

// Ledger is the per-task repeat-view dedup registry. The zero value is ready
// to use. Safe for concurrent use; the gateway serves many sessions at once.
type Ledger struct {
	mu    sync.Mutex
	tasks map[string]map[ledgerKey]fingerprint
	order map[string][]ledgerKey // FIFO eviction order per task
}

// HashFile returns the hex sha256 of path's bytes, or "" on read failure.
func HashFile(path string) string {
	data, err := os.ReadFile(path)
	if err != nil {
		return ""
	}
	sum := sha256.Sum256(data)
	return hex.EncodeToString(sum[:])
}

// Record mirrors _record_skill_view: remember a served skill_view so an
// identical repeat can be deduped. Setup-needed views are never deduped —
// readiness depends on config/env state that changes without the file
// changing. Empty taskID records nothing: no session, no stub.
func (l *Ledger) Record(taskID, name, filePath, sourcePath string, setupNeeded bool) {
	if taskID == "" || setupNeeded || sourcePath == "" {
		return
	}
	hash := HashFile(sourcePath)
	if hash == "" {
		return
	}
	key := ledgerKey{name: name, file: filePath}
	l.mu.Lock()
	defer l.mu.Unlock()
	if l.tasks == nil {
		l.tasks = map[string]map[ledgerKey]fingerprint{}
		l.order = map[string][]ledgerKey{}
	}
	cache := l.tasks[taskID]
	if cache == nil {
		cache = map[ledgerKey]fingerprint{}
		l.tasks[taskID] = cache
	}
	if _, seen := cache[key]; !seen {
		l.order[taskID] = append(l.order[taskID], key)
	}
	cache[key] = fingerprint{source: sourcePath, hash: hash}
	for len(cache) > Cap {
		victim := l.order[taskID][0]
		l.order[taskID] = l.order[taskID][1:]
		delete(cache, victim)
	}
}

// Stub is the short repeat-view result, mirroring the Python stub payload.
type Stub struct {
	Success         bool   `json:"success"`
	Status          string `json:"status"`
	AlreadyLoaded   bool   `json:"already_loaded"`
	Dedup           bool   `json:"dedup"`
	ContentReturned bool   `json:"content_returned"`
	Name            string `json:"name"`
	File            string `json:"file"`
	ContentHash     string `json:"content_hash"`
	Message         string `json:"message"`
}

// namesCoalesce mirrors the Python resolved/raw name matching: bare,
// "category/skill", and "plugin:skill" forms of the same skill coalesce.
func namesCoalesce(recorded, query string) bool {
	if recorded == query {
		return true
	}
	if strings.HasSuffix(query, "/"+recorded) || strings.HasSuffix(recorded, "/"+query) {
		return true
	}
	parts := strings.Split(query, ":")
	return parts[len(parts)-1] == recorded
}

// Check mirrors _check_skill_view_dedup: it returns the stub JSON when this
// exact skill file was already served to this task and is unchanged on disk.
// A changed or vanished file evicts the record and reports a miss, so the
// caller performs a full load (which records the new hash). reload=true is
// enforced by the caller skipping Check entirely, exactly like the Python
// tool wrapper.
func (l *Ledger) Check(taskID, name, filePath string) (string, bool) {
	if taskID == "" {
		return "", false
	}
	l.mu.Lock()
	defer l.mu.Unlock()
	cache := l.tasks[taskID]
	if cache == nil {
		return "", false
	}
	for key, fp := range cache {
		if key.file != filePath || !namesCoalesce(key.name, name) {
			continue
		}
		if HashFile(fp.source) != fp.hash {
			delete(cache, key)
			return "", false
		}
		file := filePath
		if file == "" {
			file = "SKILL.md"
		}
		stub := Stub{
			Success: true, Status: "unchanged", AlreadyLoaded: true,
			Dedup: true, ContentReturned: false, Name: key.name,
			File: file, ContentHash: fp.hash, Message: StubMessage,
		}
		data, err := json.Marshal(stub)
		if err != nil {
			return "", false
		}
		return string(data), true
	}
	return "", false
}

// Reset mirrors reset_skill_view_dedup: drop one task's ledger. Called on
// context compression, on a committed proactive tool-result prune, and on a
// failed gateway turn close — all of which leave the transcript without the
// served content.
func (l *Ledger) Reset(taskID string) {
	l.mu.Lock()
	defer l.mu.Unlock()
	delete(l.tasks, taskID)
	delete(l.order, taskID)
}

// ResetAll clears every task's ledger.
func (l *Ledger) ResetAll() {
	l.mu.Lock()
	defer l.mu.Unlock()
	l.tasks = nil
	l.order = nil
}
