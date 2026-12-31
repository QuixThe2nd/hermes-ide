package hometasks

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestOverlappingLostReply(t *testing.T) {
	for _, action := range []string{"due", "check_by", "fault", "needs_you", "finish", "drop"} {
		t.Run(action, func(t *testing.T) {
			f := newFakeDiscord(t, "g")
			f.addChannel("c", ChannelKindForum)
			e := testEnv(t, f, "c", ChannelKindForum)
			in := baseCreate()
			switch action {
			case "due":
				in.Wake.DueAt = past(1)
			case "check_by":
				in.Wake = Wake{Kind: WakeCheckBy, CheckBy: past(1)}
			case "fault":
				in.Wake = Wake{Kind: WakeExistingJob, JobID: "j"}
			}
			a := createOK(t, e, in).Task
			send := func(env *Env) error {
				var err error
				switch action {
				case "finish":
					_, err = Finish(env, a.ID, "ready")
				case "drop":
					_, err = Drop(env, a.ID, "cancelled")
				default:
					_, err = Tick(env, map[string]JobFacts{"j": {Exists: false}})
				}
				return err
			}
			// A's history is already computed when B tries the same action.
			// Lose B's response and expire Discord's short-lived nonce cache.
			proxy := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Method != "GET" || !strings.HasSuffix(r.URL.Path, "/messages") {
					f.handle(w, r)
					return
				}
				history := httptest.NewRecorder()
				f.handle(history, r)
				f.EatPostResponse = true
				_ = send(e)
				f.mu.Lock()
				f.EatPostResponse = false
				for i := range f.channels[a.ThreadID].Messages {
					f.channels[a.ThreadID].Messages[i].Nonce = ""
				}
				f.mu.Unlock()
				w.WriteHeader(history.Code)
				_, _ = w.Write(history.Body.Bytes())
			}))
			defer proxy.Close()
			first := *e
			first.APIBase, first.client = proxy.URL, nil
			var err error
			if action == "needs_you" {
				_, err = reportNeed(t, &first, a.ID, "Which build?")
			} else {
				err = send(&first)
			}
			if err != nil {
				t.Fatal(err)
			}
			if err := send(e); err != nil {
				t.Fatal(err)
			}
			if n := len(f.messages(a.ThreadID)) - 1; n != 1 {
				t.Fatalf("delivered %d messages for one action", n)
			}
		})
	}
}
