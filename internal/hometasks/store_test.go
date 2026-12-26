package hometasks

import (
	"errors"
	"os"
	"path/filepath"
	"sync"
	"testing"
	"time"
)

func TestStoreRoundTrip(t *testing.T) {
	home := t.TempDir()
	now := time.Date(2026, 12, 24, 12, 0, 0, 0, time.UTC)
	store := &Store{Version: 1, Tasks: []Task{{
		ID: "t1", Title: "A", Type: TypeReminder, State: StateOpen,
		Wake: Wake{Kind: WakeDue, DueAt: "2026-12-25T09:00:00Z"},
	}}}
	if err := SaveStore(home, store); err != nil {
		t.Fatal(err)
	}
	loaded, err := LoadStore(home)
	if err != nil {
		t.Fatal(err)
	}
	if len(loaded.Tasks) != 1 || loaded.Tasks[0].ID != "t1" {
		t.Fatalf("round trip lost the task: %+v", loaded)
	}
	info, err := os.Stat(StorePath(home))
	if err != nil {
		t.Fatal(err)
	}
	if info.Mode().Perm() != 0o600 {
		t.Fatalf("store must be 0600, got %o", info.Mode().Perm())
	}
	_ = now
}

func TestLoadMissingIsEmpty(t *testing.T) {
	store, err := LoadStore(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	if len(store.Tasks) != 0 {
		t.Fatalf("missing store must load empty, got %d tasks", len(store.Tasks))
	}
}

func TestCorruptStorePreserved(t *testing.T) {
	home := t.TempDir()
	path := StorePath(home)
	if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
		t.Fatal(err)
	}
	garbage := []byte("{not json")
	if err := os.WriteFile(path, garbage, 0o600); err != nil {
		t.Fatal(err)
	}
	_, err := LoadStore(home)
	var corrupt *CorruptError
	if !errors.As(err, &corrupt) {
		t.Fatalf("want CorruptError, got %v", err)
	}
	// The file must be preserved byte-for-byte — never replaced by an
	// empty store (invariant: corruption is reported, not hidden).
	after, _ := os.ReadFile(path)
	if string(after) != string(garbage) {
		t.Fatal("corrupt store was overwritten")
	}
	// WithStore must surface the corruption too.
	if err := WithStore(home, func(s *Store) (bool, error) { return true, nil }); !errors.As(err, &corrupt) {
		t.Fatalf("WithStore must surface CorruptError, got %v", err)
	}
}

func TestClaimFreshBlocksOther(t *testing.T) {
	now := time.Date(2026, 12, 24, 12, 0, 0, 0, time.UTC)
	task := &Task{ID: "t1"}
	nonce1, ok := task.AcquireClaim("reminder:x", now)
	if !ok {
		t.Fatal("first claim must succeed")
	}
	// A second process (fresh Task copy sharing the claims map) is blocked.
	other := &Task{ID: "t1", Claims: task.Claims}
	if _, ok := other.AcquireClaim("reminder:x", now.Add(time.Minute)); ok {
		t.Fatal("fresh claim must block another process")
	}
	if _, ok := other.AcquireClaim("reminder:x", now); ok {
		t.Fatal("fresh claim blocks even at the same instant")
	}
	if nonce1 == "" {
		t.Fatal("claim must return a nonce")
	}
}

func TestStaleClaimRetakenWithSameNonce(t *testing.T) {
	now := time.Date(2026, 12, 24, 12, 0, 0, 0, time.UTC)
	task := &Task{ID: "t1"}
	nonce1, _ := task.AcquireClaim("reminder:x", now)
	// Past the TTL: the owner crashed; the retry must reuse the SAME nonce
	// so Discord's enforce_nonce dedupes the double send.
	stale := now.Add(ClaimTTLSeconds*time.Second + time.Minute)
	nonce2, ok := task.AcquireClaim("reminder:x", stale)
	if !ok {
		t.Fatal("stale claim must be retaken")
	}
	if nonce2 != nonce1 {
		t.Fatal("stale retake must keep the original nonce for dedup")
	}
}

func TestReleaseClaim(t *testing.T) {
	now := time.Date(2026, 12, 24, 12, 0, 0, 0, time.UTC)
	task := &Task{ID: "t1"}
	task.AcquireClaim("a", now)
	task.AcquireClaim("b", now)
	task.ReleaseClaim("a")
	if _, ok := task.Claims["a"]; ok {
		t.Fatal("claim a must be released")
	}
	task.ReleaseClaim("b")
	if task.Claims != nil {
		t.Fatal("empty claims map must collapse to nil")
	}
}

func TestClaimNonceDeterministic(t *testing.T) {
	if ActionNonce("t1", "k") != ActionNonce("t1", "k") {
		t.Fatal("nonce must be deterministic per (task, key)")
	}
	if ActionNonce("t1", "k") == ActionNonce("t2", "k") {
		t.Fatal("nonce must differ per task")
	}
}

func TestWithStoreConcurrentWriters(t *testing.T) {
	home := t.TempDir()
	// Two goroutines appending through WithStore must both land — the flock
	// serialises the read-modify-write cycle.
	var wg sync.WaitGroup
	for i := range 8 {
		wg.Add(1)
		go func(i int) {
			defer wg.Done()
			_ = WithStore(home, func(s *Store) (bool, error) {
				s.Tasks = append(s.Tasks, Task{ID: ActionNonce("w", string(rune('a'+i)))[:12]})
				return true, nil
			})
		}(i)
	}
	wg.Wait()
	store, err := LoadStore(home)
	if err != nil {
		t.Fatal(err)
	}
	if len(store.Tasks) != 8 {
		t.Fatalf("lost updates under lock: %d/8 tasks", len(store.Tasks))
	}
}

func TestResolveTaskByIDOrThread(t *testing.T) {
	store := &Store{Tasks: []Task{{ID: "t1", ThreadID: "th9"}}}
	if store.ResolveTask("t1") == nil {
		t.Fatal("resolve by id")
	}
	if store.ResolveTask("th9") == nil {
		t.Fatal("resolve by thread id")
	}
	if store.ResolveTask("nope") != nil {
		t.Fatal("unknown ref must miss")
	}
	store.Tasks[0].resetDisplay(ChannelMeta{ID: "c"})
	store.Tasks[0].ThreadID = "th10"
	if store.ResolveTask("th9") == nil || store.ResolveTask("th10") == nil {
		t.Fatal("resolve by the replaced thread and by its replacement")
	}
	if store.ResolveTask("") != nil || (&Store{Tasks: []Task{{ID: "t2"}}}).FindByThread("") != nil {
		t.Fatal("an empty ref must miss")
	}
}

func TestRejectNonStores(t *testing.T) {
	for _, text := range []string{`null`, `{}`, `{"jobs":[]}`, `{"version":1}`, `{"version":1,"tasks":null}`, `{"version":1,"tasks":[{}]}`, `{"version":2,"tasks":[]}`} {
		t.Run(text, func(t *testing.T) {
			home := t.TempDir()
			path := StorePath(home)
			if err := os.MkdirAll(filepath.Dir(path), 0700); err != nil {
				t.Fatal(err)
			}
			if err := os.WriteFile(path, []byte(text), 0600); err != nil {
				t.Fatal(err)
			}
			err := WithStore(home, func(s *Store) (bool, error) { return true, nil })
			var corrupt *CorruptError
			if raw, _ := os.ReadFile(path); !errors.As(err, &corrupt) || string(raw) != text {
				t.Fatalf("not preserved: %s (%v)", raw, err)
			}
		})
	}
}
