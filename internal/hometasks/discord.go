package hometasks

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"slices"
	"strings"
	"time"
)

// GetMessage fetches one message; the Thread field carries the thread
// created from it, if any (Discord allows one thread per message — this is
// how a crash between thread-create and save adopts instead of duplicating).
func (c *Client) GetMessage(channelID, messageID string) (*Message, error) {
	raw, err := c.do("GET", "/channels/"+channelID+"/messages/"+messageID, nil)
	if err != nil {
		return nil, err
	}
	var msg Message
	if err := json.Unmarshal(raw, &msg); err != nil {
		return nil, errf("decoding message: %v", err)
	}
	return &msg, nil
}

// DefaultAPIBase is Discord's REST base; tests inject an httptest URL.
const DefaultAPIBase = "https://discord.com/api/v10"

const userAgent = "DiscordBot (https://github.com/hermes-agent, 1.0)"

// maxRetryAfter is the longest 429 backoff worth waiting out in place.
const maxRetryAfter = 10 * time.Second

// Client is a minimal Discord REST client for the task feature. The token
// arrives inside the stdio request — never argv, never logged; no error
// built here echoes an Authorization header.
type Client struct {
	Token   string
	BaseURL string
	HTTP    *http.Client
	// Sleep is overridable in tests; production uses time.Sleep.
	Sleep func(time.Duration)
	// Deadline, when set, ends every request: a tick shares its time fairly.
	Deadline time.Time
	clock    func() time.Time // what Deadline is measured against
	botID    string
}

// APIError is a Discord non-2xx response.
type APIError struct {
	Status int
	Code   int // Discord's own error code, when the body carries one
	Body   string
}

func (e *APIError) Error() string {
	return fmt.Sprintf("discord returned %d: %s", e.Status, e.Body)
}

// IsNotFound reports a Discord 404 (deleted channel/thread/message).
func IsNotFound(err error) bool { return hasStatus(err, 404) }

// IsRateLimited reports a 429 that outlasted the client's one retry.
func IsRateLimited(err error) bool { return hasStatus(err, 429) }

// IsArchived reports an edit refused because its thread is archived.
func IsArchived(err error) bool {
	var apiErr *APIError
	return errors.As(err, &apiErr) && apiErr.Code == 50083
}

// isRejected reports a 4xx: Discord answered and did nothing. A 5xx or a lost
// connection proves neither.
func isRejected(err error) bool {
	var apiErr *APIError
	return errors.As(err, &apiErr) && apiErr.Status >= 400 && apiErr.Status < 500
}

func hasStatus(err error, status int) bool {
	var apiErr *APIError
	return errors.As(err, &apiErr) && apiErr.Status == status
}

// Channel is the subset of a Discord channel/thread object we read.
type Channel struct {
	ID       string `json:"id"`
	Name     string `json:"name"`
	Type     int    `json:"type"`
	ParentID string `json:"parent_id"`
	// Thread metadata, flattened by our decode.
	Archived         bool   `json:"archived"`
	ArchiveChangedAt string `json:"archive_timestamp"`
}

// Message is the subset of a Discord message object we read.
type Message struct {
	ID      string `json:"id"`
	Content string `json:"content"`
	Author  struct {
		ID string `json:"id"`
	} `json:"author"`
	Thread *Channel `json:"thread,omitempty"`
}

// NewClient builds a production client.
func NewClient(token, baseURL string) *Client {
	if baseURL == "" {
		baseURL = DefaultAPIBase
	}
	return &Client{
		Token:   token,
		BaseURL: strings.TrimRight(baseURL, "/"),
		HTTP:    &http.Client{Timeout: 8 * time.Second},
		Sleep:   time.Sleep,
		clock:   time.Now,
	}
}

// do performs one request, retrying exactly once on 429 after retry_after.
// It never includes the token in returned errors.
func (c *Client) do(method, path string, body any) (json.RawMessage, error) {
	var payload []byte
	if body != nil {
		var err error
		payload, err = json.Marshal(body)
		if err != nil {
			return nil, errf("encoding request: %v", err)
		}
	}
	attempt := func() (int, []byte, error) {
		ctx := context.Background()
		if !c.Deadline.IsZero() {
			var cancel context.CancelFunc
			ctx, cancel = context.WithDeadline(ctx, c.Deadline)
			defer cancel()
		}
		req, err := http.NewRequestWithContext(ctx, method, c.BaseURL+path, bytes.NewReader(payload))
		if err != nil {
			return 0, nil, errf("building request: %v", err)
		}
		req.Header.Set("Authorization", "Bot "+c.Token)
		req.Header.Set("User-Agent", userAgent)
		if body != nil {
			req.Header.Set("Content-Type", "application/json")
		}
		resp, err := c.HTTP.Do(req)
		if err != nil {
			return 0, nil, errf("network error: %v", err)
		}
		defer resp.Body.Close()
		raw, err := io.ReadAll(io.LimitReader(resp.Body, 4<<20))
		if err != nil {
			return 0, nil, errf("reading response: %v", err)
		}
		return resp.StatusCode, raw, nil
	}
	status, raw, err := attempt()
	if err != nil {
		return nil, err
	}
	if status == 429 {
		// A long wait is the caller's to schedule: renames can be refused for
		// ten minutes, and retrying early would only fail again.
		if wait := retryAfter(raw); wait <= maxRetryAfter && (c.Deadline.IsZero() || c.Deadline.Sub(c.clock()) > wait) {
			c.Sleep(wait)
			if status, raw, err = attempt(); err != nil {
				return nil, err
			}
		}
	}
	if status == 401 {
		return nil, errf("discord rejected the bot token (401)")
	}
	if status == 403 {
		return nil, &APIError{Status: 403, Body: "missing permission (403): " + snippet(raw)}
	}
	if status < 200 || status > 299 {
		var detail struct {
			Code int `json:"code"`
		}
		_ = json.Unmarshal(raw, &detail)
		return nil, &APIError{Status: status, Code: detail.Code, Body: snippet(raw)}
	}
	return raw, nil
}

func retryAfter(raw []byte) time.Duration {
	var parsed struct {
		RetryAfter float64 `json:"retry_after"`
	}
	if json.Unmarshal(raw, &parsed) != nil || parsed.RetryAfter <= 0 {
		return 0
	}
	return time.Duration(parsed.RetryAfter * float64(time.Second))
}

func snippet(raw []byte) string {
	s := string(raw)
	if len(s) > 200 {
		return s[:200]
	}
	return s
}

// decodeThread normalises Discord's thread object (archived lives under
// thread_metadata) into Channel.
func decodeThread(raw json.RawMessage) (*Channel, error) {
	var wire struct {
		ID       string `json:"id"`
		Name     string `json:"name"`
		Type     int    `json:"type"`
		ParentID string `json:"parent_id"`
		Meta     struct {
			Archived  bool   `json:"archived"`
			ChangedAt string `json:"archive_timestamp"`
		} `json:"thread_metadata"`
	}
	if err := json.Unmarshal(raw, &wire); err != nil {
		return nil, errf("decoding thread: %v", err)
	}
	return &Channel{ID: wire.ID, Name: wire.Name, Type: wire.Type, ParentID: wire.ParentID,
		Archived: wire.Meta.Archived, ArchiveChangedAt: wire.Meta.ChangedAt}, nil
}

// GetChannel fetches a channel or thread; 404 surfaces as IsNotFound.
func (c *Client) GetChannel(id string) (*Channel, error) {
	raw, err := c.do("GET", "/channels/"+id, nil)
	if err != nil {
		return nil, err
	}
	return decodeThread(raw)
}

// listThreads reads one page of threads, and whether Discord has more.
func (c *Client) listThreads(path string) (threads []Channel, more bool, err error) {
	raw, err := c.do("GET", path, nil)
	if err != nil {
		return nil, false, err
	}
	var page struct {
		Threads []json.RawMessage `json:"threads"`
		HasMore bool              `json:"has_more"`
	}
	if err := json.Unmarshal(raw, &page); err != nil {
		return nil, false, errf("decoding threads: %v", err)
	}
	for _, rawThread := range page.Threads {
		thread, err := decodeThread(rawThread)
		if err != nil {
			return nil, false, err
		}
		threads = append(threads, *thread)
	}
	return threads, page.HasMore, nil
}

// ListActiveThreads returns the guild's active (unarchived) threads.
func (c *Client) ListActiveThreads(guildID string) ([]Channel, error) {
	threads, _, err := c.listThreads("/guilds/" + guildID + "/threads/active")
	return threads, err
}

// FindActiveThread checks the opening post, not arbitrary replies. Forum
// creation has no documented nonce protection. Only a visible orphan with an
// intact marker can be recovered this way. Threads in skip belong to other
// tasks. One unreadable thread does not end the search, but without a match it
// leaves the answer unknown, which is an error: the caller would otherwise
// create a duplicate.
func (c *Client) FindActiveThread(guildID, parentID, name, taskID string, skip ...string) (string, string, error) {
	threads, err := c.ListActiveThreads(guildID)
	if err != nil {
		return "", "", err
	}
	threads = slices.DeleteFunc(threads, func(thread Channel) bool {
		return thread.ParentID != parentID || (name != "" && thread.Name != name)
	})
	id, first, unread := c.threadOpenedBy(taskID, threads, skip)
	return id, first, cannotTell(unread)
}

// FindArchivedThread is FindActiveThread for the threads archived since then,
// which Discord lists by channel, the last archived first.
func (c *Client) FindArchivedThread(parentID, taskID string, since time.Time, skip ...string) (string, string, error) {
	var unread []error
	query := url.Values{"limit": {"100"}}
	for {
		threads, more, err := c.listThreads("/channels/" + parentID + "/threads/archived/public?" + query.Encode())
		if err != nil {
			return "", "", err
		}
		if early := slices.IndexFunc(threads, func(thread Channel) bool {
			at, err := ParseTime(thread.ArchiveChangedAt)
			return err == nil && at.Before(since)
		}); early >= 0 {
			threads, more = threads[:early], false
		}
		id, first, failed := c.threadOpenedBy(taskID, threads, skip)
		if id != "" {
			return id, first, nil
		}
		unread = append(unread, failed...)
		if !more {
			return "", "", cannotTell(unread)
		}
		if len(threads) == 0 || threads[len(threads)-1].ArchiveChangedAt == query.Get("before") {
			return "", "", cannotTell(append(unread, errf("the list of archived threads does not go on")))
		}
		query.Set("before", threads[len(threads)-1].ArchiveChangedAt)
	}
}

// threadOpenedBy returns the thread whose opening post carries the task's ID,
// or the errors of those that could not be read.
func (c *Client) threadOpenedBy(taskID string, threads []Channel, skip []string) (id, first string, unread []error) {
	for _, thread := range threads {
		if slices.Contains(skip, thread.ID) {
			continue
		}
		var opening []Message
		raw, err := c.do("GET", "/channels/"+thread.ID+"/messages?after=0&limit=1", nil)
		if err == nil {
			err = json.Unmarshal(raw, &opening)
		}
		if err == nil && len(opening) > 0 && strings.HasPrefix(opening[0].Content, TaskIDMarker(taskID)+"\n") {
			var ours bool
			if ours, err = c.authored(opening[0]); ours {
				return thread.ID, opening[0].ID, nil
			}
		}
		if err != nil && !IsNotFound(err) {
			unread = append(unread, errf("thread %s: %v", thread.ID, err))
		}
	}
	return "", "", unread
}

func cannotTell(unread []error) error {
	if len(unread) == 0 {
		return nil
	}
	return errf("cannot tell whether this task already has a thread, so not creating another: %v", errors.Join(unread...))
}

// notifyOnly limits who a message may ping. Titles, instructions and cron
// errors are untrusted text that can contain @everyone, roles or users.
func notifyOnly(userIDs ...string) map[string]any {
	allowed := map[string]any{"parse": []string{}}
	if len(userIDs) > 0 {
		allowed["users"] = userIDs
	}
	return allowed
}

// PostMessage posts content to a channel/thread, notifying only the given
// users. A non-empty nonce is sent with enforce_nonce so a retried send
// dedupes server-side. The full text always lives in the task record; the
// display clips.
func (c *Client) PostMessage(channelID, content, nonce string, notify ...string) (string, error) {
	var nonces []string
	if nonce != "" {
		nonces = []string{nonce}
	}
	msg, err := c.post(channelID, content, nonces, notify...)
	return msg.ID, err
}

// post sends one message that delivers every action in nonces. Discord dedupes
// by the first only, so the message it returns can be an earlier one without
// the others.
func (c *Client) post(channelID, content string, nonces []string, notify ...string) (msg Message, err error) {
	body := map[string]any{"content": markedContent(content, nonces), "allowed_mentions": notifyOnly(notify...)}
	if len(nonces) > 0 {
		body["nonce"] = nonces[0]
		body["enforce_nonce"] = true
	}
	raw, err := c.do("POST", "/channels/"+channelID+"/messages", body)
	if err != nil {
		return msg, err
	}
	if err := json.Unmarshal(raw, &msg); err != nil {
		return msg, errf("decoding message: %v", err)
	}
	return msg, nil
}

// EditMessage rewrites a message body (text-mode starter state display).
func (c *Client) EditMessage(channelID, messageID, content string) error {
	_, err := c.do("PATCH", "/channels/"+channelID+"/messages/"+messageID,
		map[string]any{"content": ClipMessage(content), "allowed_mentions": notifyOnly()})
	return err
}

// MessageWithNonce finds the message we posted under a nonce.
func (c *Client) MessageWithNonce(channelID, nonce string) (string, bool, error) {
	if nonce == "" {
		return "", false, nil
	}
	found, err := c.messagesWithNonces(channelID, []string{nonce})
	return found[nonce], found[nonce] != "", err
}

// messagesWithNonces returns the latest message ID by nonce. Discord echoes
// the nonce on POST but omits it from history. Match the corresponding marker
// only on our own messages, never on a user's copy.
func (c *Client) messagesWithNonces(channelID string, nonces []string) (map[string]string, error) {
	raw, err := c.do("GET", "/channels/"+channelID+"/messages?limit=50", nil)
	if err != nil {
		return nil, err
	}
	var messages []Message
	if err := json.Unmarshal(raw, &messages); err != nil {
		return nil, errf("decoding messages: %v", err)
	}
	found := map[string]string{}
	for _, msg := range messages {
		markers := leadingMarkers(msg.Content)
		for _, nonce := range nonces {
			if found[nonce] != "" || !slices.Contains(markers, deliveryMarker(nonce)) {
				continue
			}
			ours, err := c.authored(msg)
			if err != nil {
				return nil, err
			}
			if ours {
				found[nonce] = msg.ID
			}
		}
	}
	return found, nil
}

func (c *Client) authored(msg Message) (bool, error) {
	if c.botID == "" {
		raw, err := c.do("GET", "/users/@me", nil)
		if err != nil {
			return false, err
		}
		var user struct {
			ID string `json:"id"`
		}
		if json.Unmarshal(raw, &user) != nil || user.ID == "" {
			return false, errf("cannot verify Discord bot identity")
		}
		c.botID = user.ID
	}
	return msg.Author.ID == c.botID, nil
}

// CreateForumThread creates a forum post (thread + first message in one
// call) with the state tag applied. Returns thread and first-message ids.
func (c *Client) CreateForumThread(channelID, name, content string, tagIDs []string) (string, string, error) {
	message := map[string]any{"content": ClipMessage(content), "allowed_mentions": notifyOnly()}
	body := map[string]any{
		"name":                  name,
		"auto_archive_duration": ThreadAutoArchive,
		"message":               message,
	}
	if len(tagIDs) > 0 {
		body["applied_tags"] = tagIDs
	}
	raw, err := c.do("POST", "/channels/"+channelID+"/threads", body)
	if err != nil {
		return "", "", err
	}
	thread, err := decodeThread(raw)
	if err != nil {
		return "", "", err
	}
	var withMessage struct {
		Message Message `json:"message"`
	}
	_ = json.Unmarshal(raw, &withMessage)
	return thread.ID, withMessage.Message.ID, nil
}

// CreateThreadFromMessage opens a public thread (type 11) on an existing
// starter message — the text-channel mode.
func (c *Client) CreateThreadFromMessage(channelID, messageID, name string) (string, error) {
	raw, err := c.do("POST",
		"/channels/"+channelID+"/messages/"+messageID+"/threads",
		map[string]any{
			"name":                  name,
			"type":                  11,
			"auto_archive_duration": ThreadAutoArchive,
		})
	if err != nil {
		return "", err
	}
	thread, err := decodeThread(raw)
	if err != nil {
		return "", err
	}
	return thread.ID, nil
}

// ArchiveThread sets a thread's archived flag (reopen when false).
func (c *Client) ArchiveThread(threadID string, archived bool) error {
	_, err := c.do("PATCH", "/channels/"+threadID, map[string]any{"archived": archived})
	return err
}

// SetAppliedTags replaces a forum thread's applied tags; none clears them.
func (c *Client) SetAppliedTags(threadID string, tagIDs []string) error {
	_, err := c.do("PATCH", "/channels/"+threadID, map[string]any{"applied_tags": append([]string{}, tagIDs...)})
	return err
}

// RenameThread renames a thread. Discord allows about two renames per ten
// minutes, so callers treat a 429 as "later".
func (c *Client) RenameThread(threadID, name string) error {
	_, err := c.do("PATCH", "/channels/"+threadID, map[string]any{"name": name})
	return err
}
