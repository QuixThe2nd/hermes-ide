package ctxmode

import (
	"bufio"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"syscall"
	"time"
	"unicode/utf8"
)

const (
	// maxSources and maxSessionBytes bound one session's retention. Cut results
	// are a short-lived convenience, not an archive: beyond this the oldest
	// sources are deleted so a long-running session cannot fill the disk.
	maxSources          = 200
	maxSessionBytes     = 64 << 20
	searchChunkBytes    = 4096
	maxSearchSourceFile = 8 << 20
	defaultHitLimit     = 8
	indexFilename       = "index.jsonl"
	sourceDirname       = "src"
	sessionMarker       = ".session"
	lockFilename        = ".lock"
)

// Source is one stored tool result.
type Source struct {
	ID        string    `json:"id"`
	Tool      string    `json:"tool"`
	Intent    string    `json:"intent"`
	Bytes     int       `json:"bytes"`
	CreatedAt time.Time `json:"created_at"`
}

// record is the index line: Source plus what Cut actually handed the model.
// Returned stays out of Source because it is bookkeeping for Stats, not part
// of the source's identity.
type record struct {
	Source
	Returned int `json:"returned"`
}

// Hit is one matching chunk from Search.
type Hit struct {
	Source    string
	Tool      string
	StartLine int
	EndLine   int
	Text      string
	Score     float64
}

// Line renders the hit as the one output line the search subcommand prints:
// the source header, then the excerpt that starts where the query matched.
func (h Hit) Line(terms []string, limit int) string {
	return fmt.Sprintf("[%s %s lines %d-%d] %s",
		h.Source, h.Tool, h.StartLine, h.EndLine, Snippet(h.Text, terms, limit))
}

// HitTextLimit is how many bytes of a chunk one printed hit shows. One hit is
// one output line; the excerpt is there to identify the match, not to deliver
// the chunk — ctx_search again with the source returns the surrounding lines.
const HitTextLimit = 400

// Snippet returns chunk text as a single line, beginning at the first line of
// the chunk that holds one of terms (case-insensitive). Without that, a hit's
// header names lines 1472-1524 while the printed text is the chunk's opening
// lines and the term is nowhere in it. When no single line carries a term —
// the score came from a partial ("connect" scoring "connection") — the excerpt
// falls back to the chunk start so the hit still shows its opening context.
func Snippet(text string, terms []string, limit int) string {
	start := termLineOffset(text, terms)
	return oneLine(text[start:], limit)
}

// termLineOffset is the byte offset where the first line containing a term
// begins, or 0 when no line does.
func termLineOffset(text string, terms []string) int {
	if len(terms) == 0 {
		return 0
	}
	offset := 0
	for _, line := range strings.SplitAfter(text, "\n") {
		lower := strings.ToLower(line)
		for _, term := range terms {
			if term == "" {
				continue
			}
			if strings.Contains(lower, strings.ToLower(term)) {
				return offset
			}
		}
		offset += len(line)
	}
	return 0
}

// oneLine collapses whitespace runs so one hit prints as one output line, then
// cuts at limit bytes without splitting a UTF-8 rune. A non-positive limit
// keeps the whole collapsed text.
func oneLine(text string, limit int) string {
	collapsed := strings.Join(strings.Fields(text), " ")
	if limit <= 0 || len(collapsed) <= limit {
		return collapsed
	}
	cut := limit
	for cut > 0 && !utf8.RuneStart(collapsed[cut]) {
		cut--
	}
	return collapsed[:cut]
}

// Stats is the session overview printed by the stats subcommand.
type Stats struct {
	Sources  int
	Stored   int64
	Returned int64
	Session  string
}

// Store is one session's directory: an append-only index plus the raw texts.
type Store struct {
	base    string
	session string
	dir     string
	// Budget is the cut budget this session ran with. Stats uses it to report
	// what went to the model; zero means DefaultBudget.
	Budget int
	mu     sync.Mutex
}

// OpenStore resolves (creating when needed) the directory for one session.
// The session key is sanitized to [A-Za-z0-9._-]; a raw name that collides
// with a different raw name after sanitizing gets a short hash suffix so two
// sessions never share a directory.
func OpenStore(base, session string) (*Store, error) {
	if strings.TrimSpace(base) == "" {
		return nil, errors.New("ctxmode: store base directory is empty")
	}
	if strings.TrimSpace(session) == "" {
		session = "shared"
	}
	dir, err := claimSessionDir(base, session)
	if err != nil {
		return nil, err
	}
	return &Store{base: base, session: session, dir: dir}, nil
}

func claimSessionDir(base, session string) (string, error) {
	key := sanitizeSession(session)
	suffixes := []string{"", "-" + shortHash(session, 6), "-" + shortHash(session, 12)}
	for _, suffix := range suffixes {
		dir := filepath.Join(base, key+suffix)
		if err := os.MkdirAll(filepath.Join(dir, sourceDirname), 0o755); err != nil {
			return "", fmt.Errorf("ctxmode: create session dir %s: %w", dir, err)
		}
		marker := filepath.Join(dir, sessionMarker)
		file, err := os.OpenFile(marker, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0o644)
		if err == nil {
			_, writeErr := file.WriteString(session + "\n")
			closeErr := file.Close()
			if writeErr != nil {
				return "", writeErr
			}
			if closeErr != nil {
				return "", closeErr
			}
			return dir, nil
		}
		if !errors.Is(err, os.ErrExist) {
			return "", fmt.Errorf("ctxmode: claim session dir %s: %w", dir, err)
		}
		raw, readErr := os.ReadFile(marker)
		if readErr == nil && strings.TrimSpace(string(raw)) == session {
			return dir, nil
		}
	}
	return "", fmt.Errorf("ctxmode: session key collision for %q", session)
}

func sanitizeSession(session string) string {
	var b strings.Builder
	for _, r := range session {
		switch {
		case r >= 'a' && r <= 'z', r >= 'A' && r <= 'Z', r >= '0' && r <= '9', r == '.', r == '_', r == '-':
			b.WriteRune(r)
		default:
			b.WriteByte('-')
		}
	}
	key := strings.Trim(b.String(), ".-_")
	if key == "" {
		key = "session"
	}
	if len(key) > 64 { // keep the directory name inside common filename limits
		key = key[:64]
	}
	return key
}

func shortHash(value string, n int) string {
	sum := sha256.Sum256([]byte(value))
	return hex.EncodeToString(sum[:])[:n]
}

// Add persists text and appends one index record. It enforces retention on
// every call: at most maxSources records and maxSessionBytes per session,
// oldest removed first, so a session can never grow without bound.
func (s *Store) Add(tool, intent, text string) (Source, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	unlock, err := s.acquireLock()
	if err != nil {
		return Source{}, err
	}
	defer unlock()

	var src Source
	for attempt := 0; ; attempt++ {
		id := sourceID(tool, text, attempt)
		if _, err := os.Stat(s.sourcePath(id)); errors.Is(err, os.ErrNotExist) {
			src = Source{
				ID:        id,
				Tool:      tool,
				Intent:    intent,
				Bytes:     len(text),
				CreatedAt: time.Now().UTC(),
			}
			break
		}
		if attempt > 8 {
			return Source{}, errors.New("ctxmode: could not mint a unique source id")
		}
	}
	if err := os.WriteFile(s.sourcePath(src.ID), []byte(text), 0o600); err != nil {
		return Source{}, fmt.Errorf("ctxmode: write source %s: %w", src.ID, err)
	}

	budget := s.Budget
	if budget <= 0 {
		budget = DefaultBudget
	}
	returned := len(text)
	if cut := Cut(text, Options{Budget: budget, Intent: intent, Tool: tool, SourceID: src.ID}); cut.Cut {
		returned = cut.KeptBytes
	}
	line, err := json.Marshal(record{Source: src, Returned: returned})
	if err != nil {
		return Source{}, err
	}
	index, err := os.OpenFile(filepath.Join(s.dir, indexFilename), os.O_APPEND|os.O_CREATE|os.O_WRONLY, 0o600)
	if err != nil {
		return Source{}, fmt.Errorf("ctxmode: open index: %w", err)
	}
	_, writeErr := index.Write(append(line, '\n'))
	closeErr := index.Close()
	if writeErr != nil {
		return Source{}, fmt.Errorf("ctxmode: append index: %w", writeErr)
	}
	if closeErr != nil {
		return Source{}, closeErr
	}

	if err := s.prune(); err != nil {
		// The source is persisted; retention runs again on the next Add.
		return src, nil
	}
	return src, nil
}

func sourceID(tool, text string, attempt int) string {
	seed := fmt.Sprintf("%s|%d|%d|%d", tool, time.Now().UnixNano(), len(text), attempt)
	sum := sha256.Sum256([]byte(seed))
	return "s-" + hex.EncodeToString(sum[:])[:6]
}

func (s *Store) prune() error {
	records, err := s.readIndex()
	if err != nil {
		return err
	}
	total := int64(0)
	for _, r := range records {
		total += int64(r.Bytes)
	}
	drop := 0
	for drop < len(records) && (len(records)-drop > maxSources || total > maxSessionBytes) {
		total -= int64(records[drop].Bytes)
		_ = os.Remove(s.sourcePath(records[drop].ID))
		drop++
	}
	if drop == 0 {
		return nil
	}
	return s.rewriteIndex(records[drop:])
}

func (s *Store) rewriteIndex(records []record) error {
	path := filepath.Join(s.dir, indexFilename)
	tmp := path + ".tmp"
	file, err := os.OpenFile(tmp, os.O_CREATE|os.O_TRUNC|os.O_WRONLY, 0o600)
	if err != nil {
		return err
	}
	writer := bufio.NewWriter(file)
	for _, r := range records {
		line, err := json.Marshal(r)
		if err != nil {
			continue
		}
		if _, err := writer.Write(append(line, '\n')); err != nil {
			file.Close()
			return err
		}
	}
	if err := writer.Flush(); err != nil {
		file.Close()
		return err
	}
	if err := file.Sync(); err != nil {
		file.Close()
		return err
	}
	if err := file.Close(); err != nil {
		return err
	}
	return os.Rename(tmp, path)
}

// Search scores 4 KiB chunks of every stored source against queries and
// returns the best hits, newest budget first. Sources over 8 MiB are skipped
// unless sourceID pins that exact source, so one huge dump cannot make every
// search slow.
func (s *Store) Search(queries []string, sourceID string, limit int) ([]Hit, error) {
	if limit <= 0 {
		limit = defaultHitLimit
	}
	records, err := s.readIndex()
	if err != nil {
		return nil, err
	}
	terms := Terms(strings.Join(queries, " "))
	if len(terms) == 0 {
		return nil, nil
	}
	var hits []Hit
	for _, rec := range records {
		if sourceID != "" && rec.ID != sourceID {
			continue
		}
		if sourceID == "" && rec.Bytes > maxSearchSourceFile {
			continue
		}
		data, err := os.ReadFile(s.sourcePath(rec.ID))
		if err != nil {
			continue
		}
		for _, chunk := range Split(string(data), searchChunkBytes) {
			score := Score(chunk, terms)
			if score <= 0 {
				continue
			}
			hits = append(hits, Hit{
				Source:    rec.ID,
				Tool:      rec.Tool,
				StartLine: chunk.StartLine,
				EndLine:   chunk.EndLine,
				Text:      chunk.Text,
				Score:     score,
			})
		}
	}
	sort.SliceStable(hits, func(i, j int) bool {
		if hits[i].Score != hits[j].Score {
			return hits[i].Score > hits[j].Score
		}
		if hits[i].Source != hits[j].Source {
			return hits[i].Source < hits[j].Source
		}
		return hits[i].StartLine < hits[j].StartLine
	})
	if len(hits) > limit {
		hits = hits[:limit]
	}
	return hits, nil
}

// Stats reports the session's source count and byte totals.
func (s *Store) Stats() (Stats, error) {
	records, err := s.readIndex()
	if err != nil {
		return Stats{}, err
	}
	stats := Stats{Sources: len(records), Session: s.session}
	for _, r := range records {
		stats.Stored += int64(r.Bytes)
		stats.Returned += int64(r.Returned)
	}
	return stats, nil
}

func (s *Store) readIndex() ([]record, error) {
	file, err := os.Open(filepath.Join(s.dir, indexFilename))
	if errors.Is(err, os.ErrNotExist) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	defer file.Close()
	var records []record
	scanner := bufio.NewScanner(file)
	scanner.Buffer(make([]byte, 0, 64*1024), 1<<20)
	for scanner.Scan() {
		line := strings.TrimSpace(scanner.Text())
		if line == "" {
			continue
		}
		var rec record
		if err := json.Unmarshal([]byte(line), &rec); err != nil || rec.ID == "" {
			continue // a torn append from an interrupted writer is not a source
		}
		records = append(records, rec)
	}
	return records, scanner.Err()
}

func (s *Store) sourcePath(id string) string {
	return filepath.Join(s.dir, sourceDirname, id+".txt")
}

// acquireLock serializes Add's read-modify-write across processes (the CLI is
// one process per tool result). syscall.Flock matches the repo's other
// file-backed stores; an in-process mutex alone would not.
func (s *Store) acquireLock() (func(), error) {
	file, err := os.OpenFile(filepath.Join(s.dir, lockFilename), os.O_CREATE|os.O_RDWR, 0o600)
	if err != nil {
		return nil, fmt.Errorf("ctxmode: open store lock: %w", err)
	}
	if err := syscall.Flock(int(file.Fd()), syscall.LOCK_EX); err != nil {
		file.Close()
		return nil, fmt.Errorf("ctxmode: lock store: %w", err)
	}
	return func() {
		syscall.Flock(int(file.Fd()), syscall.LOCK_UN)
		file.Close()
	}, nil
}
