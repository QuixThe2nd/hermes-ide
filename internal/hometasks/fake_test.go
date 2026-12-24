package hometasks

// Fake Discord HTTP server for tests: an in-memory channel/message store
// behind httptest, implementing exactly the routes Client uses, including
// nonce dedup, thread_metadata, and a "stored but response failed" mode for
// crash-after-send coverage.

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"sort"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"
)

type fakeMessage struct {
	ID      string
	Nonce   string
	Content string
	Author  string
}

func (m fakeMessage) history() map[string]any {
	author := m.Author
	if author == "" {
		author = "our-bot"
	}
	return map[string]any{"id": m.ID, "author": map[string]string{"id": author}, "content": m.Content}
}

type fakeChannel struct {
	ID          string
	Name        string
	Type        int
	ParentID    string
	Archived    bool
	ArchivedAt  time.Time
	AppliedTags []string
	Messages    []fakeMessage
	// ThreadOf records the message a thread was created from (text mode).
	ThreadOf string
}

type fakeDiscord struct {
	t  *testing.T
	sr *httptest.Server

	mu       sync.Mutex
	nextID   int
	channels map[string]*fakeChannel
	guildID  string

	// EatPostResponse, when true, stores a posted message but answers 500 —
	// the crash-after-send shape the nonce self-heal exists for.
	EatPostResponse bool
	// FailPosts, when > 0, fails the next N message posts with a 500 WITHOUT
	// storing anything — a clean Discord failure the tick must survive and
	// retry immediately (no 15-minute claim stall).
	FailPosts int
	// Before sees every request ahead of the store lookup, outside f.mu.
	// Returning true means it already answered (outage, refusal, delay).
	Before func(w http.ResponseWriter, method, path string, body []byte) bool
}

func newFakeDiscord(t *testing.T, guildID string) *fakeDiscord {
	t.Helper()
	f := &fakeDiscord{t: t, channels: map[string]*fakeChannel{}, guildID: guildID}
	f.sr = httptest.NewServer(http.HandlerFunc(f.handle))
	t.Cleanup(f.sr.Close)
	return f
}

func (f *fakeDiscord) baseURL() string { return f.sr.URL }

func (f *fakeDiscord) addChannel(id string, kind int) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.channels[id] = &fakeChannel{ID: id, Type: kind}
}

func (f *fakeDiscord) channel(id string) *fakeChannel {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.channels[id]
}

func (f *fakeDiscord) setArchived(id string, archived bool) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if ch := f.channels[id]; ch != nil {
		f.archive(ch, archived)
	}
}

// archive dates the change like Discord: each one later than the last.
func (f *fakeDiscord) archive(ch *fakeChannel, archived bool) {
	f.nextID++
	ch.Archived, ch.ArchivedAt = archived, testNow.Add(time.Duration(f.nextID)*time.Second)
}

func (f *fakeDiscord) deleteChannel(id string) {
	f.mu.Lock()
	defer f.mu.Unlock()
	delete(f.channels, id)
}

// messages returns the message contents of one channel/thread.
func (f *fakeDiscord) messages(id string) []fakeMessage {
	f.mu.Lock()
	defer f.mu.Unlock()
	ch := f.channels[id]
	if ch == nil {
		return nil
	}
	out := make([]fakeMessage, len(ch.Messages))
	copy(out, ch.Messages)
	return out
}

func (f *fakeDiscord) mintID() string {
	f.nextID++
	return strconv.Itoa(9_000_000_000_000_000_000 + f.nextID)
}

func writeJSON(w http.ResponseWriter, status int, v any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(v)
}

// refuseArchived answers as Discord does for edits in an archived thread.
func refuseArchived(w http.ResponseWriter, ch *fakeChannel) bool {
	if ch.Archived {
		writeJSON(w, http.StatusBadRequest, map[string]any{"message": "Thread is archived", "code": 50083})
	}
	return ch.Archived
}

func (f *fakeDiscord) handle(w http.ResponseWriter, r *http.Request) {
	body, _ := io.ReadAll(r.Body)
	r.Body = io.NopCloser(bytes.NewReader(body))
	path := strings.TrimPrefix(r.URL.Path, "/api/v10")
	if f.Before != nil && f.Before(w, r.Method, path, body) {
		return
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	parts := strings.Split(strings.Trim(path, "/"), "/")

	decode := func(v any) bool {
		if r.Body == nil {
			return true
		}
		defer r.Body.Close()
		if err := json.NewDecoder(r.Body).Decode(v); err != nil {
			writeJSON(w, http.StatusBadRequest, map[string]any{"message": "bad body"})
			return false
		}
		return true
	}

	switch {
	case r.Method == "GET" && path == "/users/@me":
		writeJSON(w, http.StatusOK, map[string]string{"id": "our-bot"})
	// GET /guilds/{g}/threads/active
	case r.Method == "GET" && len(parts) == 4 && parts[0] == "guilds" && parts[2] == "threads" && parts[3] == "active":
		var threads []map[string]any
		for _, ch := range f.channels {
			if ch.ParentID != "" && !ch.Archived {
				threads = append(threads, f.threadJSON(ch))
			}
		}
		writeJSON(w, http.StatusOK, map[string]any{"threads": threads})

	// GET /channels/{id}/threads/archived/public?limit=&before=
	case r.Method == "GET" && len(parts) == 5 && parts[0] == "channels" && path == "/channels/"+parts[1]+"/threads/archived/public":
		if f.channels[parts[1]] == nil {
			writeJSON(w, http.StatusNotFound, map[string]any{"message": "unknown channel"})
			return
		}
		before, _ := ParseTime(r.URL.Query().Get("before"))
		var archived []*fakeChannel
		for _, ch := range f.channels {
			if ch.ParentID == parts[1] && ch.Archived && (before.IsZero() || ch.ArchivedAt.Before(before)) {
				archived = append(archived, ch)
			}
		}
		sort.Slice(archived, func(i, k int) bool { return archived[i].ArchivedAt.After(archived[k].ArchivedAt) })
		limit, _ := strconv.Atoi(r.URL.Query().Get("limit"))
		more := len(archived) > limit
		page := []map[string]any{}
		for _, ch := range archived[:min(limit, len(archived))] {
			page = append(page, f.threadJSON(ch))
		}
		writeJSON(w, http.StatusOK, map[string]any{"threads": page, "has_more": more})

	// GET /channels/{id}/messages?limit=
	case r.Method == "GET" && len(parts) == 3 && parts[0] == "channels" && parts[2] == "messages":
		ch := f.channels[parts[1]]
		if ch == nil {
			writeJSON(w, http.StatusNotFound, map[string]any{"message": "unknown channel"})
			return
		}
		var msgs []map[string]any
		for _, m := range ch.Messages {
			msgs = append(msgs, m.history())
		}
		writeJSON(w, http.StatusOK, msgs)

	// GET /channels/{cid}/messages/{mid}
	case r.Method == "GET" && len(parts) == 4 && parts[0] == "channels" && parts[2] == "messages":
		ch := f.channels[parts[1]]
		if ch == nil {
			writeJSON(w, http.StatusNotFound, map[string]any{"message": "unknown channel"})
			return
		}
		for _, m := range ch.Messages {
			if m.ID == parts[3] {
				resp := m.history()
				// One thread per message, like Discord.
				for _, th := range f.channels {
					if th.ThreadOf == m.ID {
						resp["thread"] = f.threadJSON(th)
						break
					}
				}
				writeJSON(w, http.StatusOK, resp)
				return
			}
		}
		writeJSON(w, http.StatusNotFound, map[string]any{"message": "unknown message"})

	// POST /channels/{id}/messages
	case r.Method == "POST" && len(parts) == 3 && parts[0] == "channels" && parts[2] == "messages":
		ch := f.channels[parts[1]]
		if ch == nil {
			writeJSON(w, http.StatusNotFound, map[string]any{"message": "unknown channel"})
			return
		}
		var body struct {
			Content      string `json:"content"`
			Nonce        string `json:"nonce"`
			EnforceNonce bool   `json:"enforce_nonce"`
		}
		if !decode(&body) {
			return
		}
		if len(body.Nonce) > DiscordNonceMaxChars {
			writeJSON(w, http.StatusBadRequest,
				map[string]any{"message": "nonce too long (Discord rejects >25 chars)"})
			return
		}
		if len([]rune(body.Content)) > MaxMessageChars {
			writeJSON(w, http.StatusBadRequest,
				map[string]any{"message": "content over 2000 characters"})
			return
		}
		if f.FailPosts > 0 {
			f.FailPosts--
			writeJSON(w, http.StatusInternalServerError, map[string]any{"message": "boom"})
			return
		}
		if body.EnforceNonce && body.Nonce != "" {
			for _, m := range ch.Messages {
				if m.Nonce == body.Nonce {
					writeJSON(w, http.StatusOK,
						map[string]any{"id": m.ID, "nonce": m.Nonce, "content": m.Content})
					return
				}
			}
		}
		if ch.Archived { // measured: a post reopens an archived thread
			f.archive(ch, false)
		}
		msg := fakeMessage{ID: f.mintID(), Nonce: body.Nonce, Content: body.Content}
		ch.Messages = append(ch.Messages, msg)
		if f.EatPostResponse {
			writeJSON(w, http.StatusInternalServerError, map[string]any{"message": "boom"})
			return
		}
		writeJSON(w, http.StatusOK, map[string]any{"id": msg.ID, "nonce": msg.Nonce, "content": msg.Content})

	// PATCH /channels/{cid}/messages/{mid}
	case r.Method == "PATCH" && len(parts) == 4 && parts[0] == "channels" && parts[2] == "messages":
		ch := f.channels[parts[1]]
		if ch == nil {
			writeJSON(w, http.StatusNotFound, map[string]any{"message": "unknown channel"})
			return
		}
		if refuseArchived(w, ch) {
			return
		}
		var body struct {
			Content string `json:"content"`
		}
		if !decode(&body) {
			return
		}
		if len([]rune(body.Content)) > MaxMessageChars {
			writeJSON(w, http.StatusBadRequest,
				map[string]any{"message": "content over 2000 characters"})
			return
		}
		for i, m := range ch.Messages {
			if m.ID == parts[3] {
				ch.Messages[i].Content = body.Content
				writeJSON(w, http.StatusOK, map[string]any{"id": m.ID})
				return
			}
		}
		writeJSON(w, http.StatusNotFound, map[string]any{"message": "unknown message"})

	// POST /channels/{cid}/messages/{mid}/threads
	case r.Method == "POST" && len(parts) == 5 && parts[0] == "channels" && parts[2] == "messages" && parts[4] == "threads":
		ch := f.channels[parts[1]]
		if ch == nil {
			writeJSON(w, http.StatusNotFound, map[string]any{"message": "unknown channel"})
			return
		}
		var body struct {
			Name string `json:"name"`
		}
		if !decode(&body) {
			return
		}
		if len([]rune(body.Name)) > ThreadNameMax {
			writeJSON(w, http.StatusBadRequest,
				map[string]any{"message": "thread name over 100 characters"})
			return
		}
		th := &fakeChannel{ID: f.mintID(), Name: body.Name, Type: 11,
			ParentID: ch.ID, ThreadOf: parts[3]}
		f.channels[th.ID] = th
		writeJSON(w, http.StatusOK, f.threadJSON(th))

	// POST /channels/{id}/threads (forum)
	case r.Method == "POST" && len(parts) == 3 && parts[0] == "channels" && parts[2] == "threads":
		ch := f.channels[parts[1]]
		if ch == nil {
			writeJSON(w, http.StatusNotFound, map[string]any{"message": "unknown channel"})
			return
		}
		var body struct {
			Name        string   `json:"name"`
			AppliedTags []string `json:"applied_tags"`
			Message     struct {
				Content string `json:"content"`
				Nonce   string `json:"nonce"`
			} `json:"message"`
		}
		if !decode(&body) {
			return
		}
		if len([]rune(body.Name)) > ThreadNameMax {
			writeJSON(w, http.StatusBadRequest,
				map[string]any{"message": "thread name over 100 characters"})
			return
		}
		if len([]rune(body.Message.Content)) > MaxMessageChars {
			writeJSON(w, http.StatusBadRequest,
				map[string]any{"message": "content over 2000 characters"})
			return
		}
		if len(body.Message.Nonce) > DiscordNonceMaxChars {
			writeJSON(w, http.StatusBadRequest,
				map[string]any{"message": "nonce too long (Discord rejects >25 chars)"})
			return
		}
		th := &fakeChannel{ID: f.mintID(), Name: body.Name, Type: 11,
			ParentID: ch.ID, AppliedTags: body.AppliedTags}
		f.channels[th.ID] = th
		msg := fakeMessage{ID: f.mintID(), Nonce: body.Message.Nonce, Content: body.Message.Content}
		th.Messages = append(th.Messages, msg)
		resp := f.threadJSON(th)
		resp["message"] = map[string]any{"id": msg.ID}
		writeJSON(w, http.StatusOK, resp)

	// GET /channels/{id}
	case r.Method == "GET" && len(parts) == 2 && parts[0] == "channels":
		ch := f.channels[parts[1]]
		if ch == nil {
			writeJSON(w, http.StatusNotFound, map[string]any{"message": "unknown channel"})
			return
		}
		writeJSON(w, http.StatusOK, f.threadJSON(ch))

	// PATCH /channels/{id}
	case r.Method == "PATCH" && len(parts) == 2 && parts[0] == "channels":
		ch := f.channels[parts[1]]
		if ch == nil {
			writeJSON(w, http.StatusNotFound, map[string]any{"message": "unknown channel"})
			return
		}
		var only map[string]json.RawMessage
		_ = json.Unmarshal(body, &only)
		if _, reopens := only["archived"]; !reopens && refuseArchived(w, ch) {
			return
		}
		var body struct {
			Name        *string  `json:"name"`
			Archived    *bool    `json:"archived"`
			AppliedTags []string `json:"applied_tags"`
		}
		if !decode(&body) {
			return
		}
		if body.Name != nil {
			ch.Name = *body.Name
		}
		if body.Archived != nil {
			f.archive(ch, *body.Archived)
		}
		if body.AppliedTags != nil {
			ch.AppliedTags = body.AppliedTags
		}
		writeJSON(w, http.StatusOK, f.threadJSON(ch))

	default:
		f.t.Logf("fakeDiscord: unhandled %s %s", r.Method, r.URL.Path)
		writeJSON(w, http.StatusNotFound, map[string]any{"message": fmt.Sprintf("no route %s %s", r.Method, r.URL.Path)})
	}
}

func (f *fakeDiscord) threadJSON(ch *fakeChannel) map[string]any {
	return map[string]any{
		"id":           ch.ID,
		"name":         ch.Name,
		"type":         ch.Type,
		"parent_id":    ch.ParentID,
		"applied_tags": ch.AppliedTags,
		"thread_metadata": map[string]any{
			"archived": ch.Archived, "archive_timestamp": ch.ArchivedAt.Format(time.RFC3339Nano),
		},
	}
}

// testEnv builds an Env pointed at the fake server with a text-mode tasks
// channel already provisioned.
func testEnv(t *testing.T, f *fakeDiscord, channelID string, kind int) *Env {
	t.Helper()
	return &Env{
		Home:    t.TempDir(),
		Token:   "test-token",
		APIBase: f.baseURL() + "/api/v10",
		GuildID: f.guildID,
		OwnerID: "owner-1",
		Channel: ChannelMeta{ID: channelID, Kind: kind,
			Tags: map[string]string{TagReminder: "tag-rem", TagWaiting: "tag-wait", TagWorking: "tag-work",
				TagNeedsYou: "tag-needs", TagBroken: "tag-broken"}},
		Now: time.Date(2026, 12, 24, 12, 0, 0, 0, time.UTC),
	}
}
