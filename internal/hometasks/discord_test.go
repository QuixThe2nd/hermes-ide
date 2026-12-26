package hometasks

import (
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func TestPostMessageNonceRoundTrip(t *testing.T) {
	f := newFakeDiscord(t, "g1")
	f.addChannel("c1", ChannelKindText)
	c := NewClient("tok", f.baseURL())
	id, err := c.PostMessage("c1", "hello", "nonce-1")
	if err != nil {
		t.Fatal(err)
	}
	msgs := f.messages("c1")
	if len(msgs) != 1 || msgs[0].ID != id || msgs[0].Nonce != "nonce-1" {
		t.Fatalf("message not stored with nonce: %+v", msgs)
	}
	// Same nonce again → server dedupes, same id back.
	id2, err := c.PostMessage("c1", "hello", "nonce-1")
	if err != nil {
		t.Fatal(err)
	}
	if id2 != id || len(f.messages("c1")) != 1 {
		t.Fatal("enforce_nonce must dedupe a retried send")
	}
}

func TestMessageWithNonceFindsStored(t *testing.T) {
	f := newFakeDiscord(t, "g1")
	f.addChannel("c1", ChannelKindText)
	c := NewClient("tok", f.baseURL())
	id, _ := c.PostMessage("c1", "hello", "nonce-9")
	got, found, err := c.MessageWithNonce("c1", "nonce-9")
	if err != nil || !found || got != id {
		t.Fatalf("nonce scan: id=%q found=%v err=%v", got, found, err)
	}
	if _, found, _ := c.MessageWithNonce("c1", "absent"); found {
		t.Fatal("absent nonce must not be found")
	}
}

func TestGetChannelNotFound(t *testing.T) {
	f := newFakeDiscord(t, "g1")
	c := NewClient("tok", f.baseURL())
	_, err := c.GetChannel("missing")
	if !IsNotFound(err) {
		t.Fatalf("404 must surface as IsNotFound, got %v", err)
	}
}

func TestDecodeThreadFlattensArchived(t *testing.T) {
	raw := json.RawMessage(`{"id":"t1","name":"x","type":11,"parent_id":"c1","thread_metadata":{"archived":true}}`)
	ch, err := decodeThread(raw)
	if err != nil {
		t.Fatal(err)
	}
	if !ch.Archived || ch.ParentID != "c1" {
		t.Fatalf("archived must flatten from thread_metadata: %+v", ch)
	}
}

func Test429RetriedOnce(t *testing.T) {
	var calls int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if atomic.AddInt32(&calls, 1) == 1 {
			w.WriteHeader(429)
			_, _ = w.Write([]byte(`{"retry_after": 0.01}`))
			return
		}
		w.Write([]byte(`{"id":"m1"}`))
	}))
	defer srv.Close()
	c := NewClient("tok", srv.URL)
	c.Sleep = func(time.Duration) {}
	if _, err := c.PostMessage("c1", "hi", ""); err != nil {
		t.Fatal(err)
	}
	if atomic.LoadInt32(&calls) != 2 {
		t.Fatalf("want exactly one retry, got %d calls", calls)
	}
}

func Test429TwiceFails(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(429)
		_, _ = w.Write([]byte(`{"retry_after": 0}`))
	}))
	defer srv.Close()
	c := NewClient("tok", srv.URL)
	c.Sleep = func(time.Duration) {}
	var apiErr *APIError
	_, err := c.PostMessage("c1", "hi", "")
	if !errors.As(err, &apiErr) || apiErr.Status != 429 {
		t.Fatalf("double 429 must fail with APIError 429, got %v", err)
	}
}

func Test401And403(t *testing.T) {
	for _, status := range []int{401, 403} {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.WriteHeader(status)
			_, _ = w.Write([]byte(`{"message":"nope"}`))
		}))
		c := NewClient("secret-token", srv.URL)
		_, err := c.GetChannel("c1")
		if err == nil {
			t.Fatalf("%d must error", status)
		}
		if strings.Contains(err.Error(), "secret-token") {
			t.Fatal("errors must never echo the bot token")
		}
		srv.Close()
	}
}

func TestFindActiveThread(t *testing.T) {
	f := newFakeDiscord(t, "g1")
	f.addChannel("c1", ChannelKindForum)
	f.addChannel("th1", 11)
	f.mu.Lock()
	f.channels["th1"].ParentID = "c1"
	f.channels["th1"].Name = "wanted"
	f.channels["th1"].Messages = []fakeMessage{{ID: "first", Content: TaskIDMarker("task") + "\npost"}}
	f.channels["th2"] = &fakeChannel{ID: "th2", Name: "wanted", ParentID: "c1", Archived: true}
	f.channels["th2"].Messages = f.channels["th1"].Messages
	f.mu.Unlock()
	c := NewClient("tok", f.baseURL())
	found, first, err := c.FindActiveThread("g1", "c1", "wanted", "task")
	if err != nil || found != "th1" || first != "first" {
		t.Fatalf("archived threads must not be adopted: %+v", found)
	}
	if id, _, err := c.FindActiveThread("g1", "c1", "other", "task"); id != "" || err != nil {
		t.Fatal("name mismatch must miss")
	}
}
