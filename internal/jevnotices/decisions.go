package jevnotices

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"math"
	"net/http"
	"time"
)

const (
	// JEVDecisionsURL is the fixed Decisions endpoint used by goal intent.
	JEVDecisionsURL = "http://192.168.30.21:4000/jev/decisions"
	// JEVModel is the moving Jev alias shared with goal intent: the latest
	// preview when one exists, otherwise the same model as jev-latest.
	JEVModel           = "jev-preview"
	decisionsAttempts  = 2
	decisionsBodyLimit = 1 << 20
)

// DefaultRetrospectiveClient bounds each attempt and never forwards the bearer
// through a redirect.
func DefaultRetrospectiveClient() *http.Client {
	return &http.Client{
		Timeout: 8 * time.Second,
		CheckRedirect: func(_ *http.Request, _ []*http.Request) error {
			return http.ErrUseLastResponse
		},
	}
}

// askDecisions sends one Decisions request, retrying once when the transport
// fails or decode rejects the answers. It returns decode's result, or the last
// error class; error classes never carry request or response detail.
func askDecisions[T any](
	ctx context.Context, client *http.Client, endpoint, credential string,
	state, questions map[string]any,
	decode func(answers map[string]json.RawMessage) (T, string),
) (T, string) {
	var zero T
	payload, err := json.Marshal(map[string]any{"model": JEVModel, "state": state, "questions": questions})
	if err != nil {
		return zero, "request_encoding"
	}
	failure := ""
	for range decisionsAttempts {
		var answers map[string]json.RawMessage
		if answers, failure = postDecisions(ctx, client, endpoint, credential, payload); failure != "" {
			continue
		}
		var result T
		if result, failure = decode(answers); failure == "" {
			return result, ""
		}
	}
	return zero, failure
}

func postDecisions(ctx context.Context, client *http.Client, endpoint, credential string, payload []byte) (map[string]json.RawMessage, string) {
	request, err := http.NewRequestWithContext(ctx, http.MethodPost, endpoint, bytes.NewReader(payload))
	if err != nil {
		return nil, "invalid_endpoint"
	}
	request.Header.Set("Authorization", "Bearer "+credential)
	request.Header.Set("Content-Type", "application/json")
	response, err := client.Do(request)
	if err != nil {
		return nil, "transport_error"
	}
	defer response.Body.Close()
	if response.StatusCode < 200 || response.StatusCode >= 300 {
		return nil, fmt.Sprintf("http_%d", response.StatusCode)
	}
	body, err := io.ReadAll(io.LimitReader(response.Body, decisionsBodyLimit+1))
	if err != nil {
		return nil, "response_read"
	}
	if len(body) > decisionsBodyLimit {
		return nil, "response_too_large"
	}
	var envelope struct {
		Answers map[string]json.RawMessage `json:"answers"`
	}
	if err := json.Unmarshal(body, &envelope); err != nil {
		return nil, "invalid_json"
	}
	return envelope.Answers, ""
}

// probability accepts a decoded JSON number in [0, 1] and nothing else.
func probability(value any) (float64, bool) {
	p, ok := value.(float64)
	if !ok || math.IsNaN(p) || p < 0 || p > 1 {
		return 0, false
	}
	return p, true
}
