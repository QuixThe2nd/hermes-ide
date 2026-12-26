// Deploy-time smoke probe for the LiteLLM proxy's read-only per-route quota
// endpoint (plugins/quota_channels/litellm_quota_proxy.py). The endpoint is
// bind-mounted into the proxy process by deployment tooling outside this
// repo, and a broken mount once shipped silent: the module imported and
// mounted cleanly while FastAPI mis-wired the handler and answered 422 to
// every request. CheckQuotaEndpoint performs the same single authenticated
// GET the Python adapter performs at tick time and classifies the outcome
// so a deploy check can fail loudly on that class.

package modelaccounts

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"strings"
	"time"
)

// quotaEndpointPath mirrors ROUTE_PREFIX in the proxy module
// (plugins/quota_channels/litellm_quota_proxy.py); the route id is
// concatenated raw, exactly as the Python adapter builds the URL, so the
// probe exercises the same path the tick does.
const quotaEndpointPath = "/quota/routes/"

// ProbeVerdict classifies one quota-endpoint probe outcome.
type ProbeVerdict int

const (
	// ProbeOK: authenticated GET returned 200 with a contract-shaped body.
	ProbeOK ProbeVerdict = iota
	// ProbeAuthRejected: HTTP 401/403 — the admin credential was rejected.
	ProbeAuthRejected
	// ProbeUnknownRoute: HTTP 404 — the route id is not in the allowlist.
	ProbeUnknownRoute
	// ProbeWiringBroken: HTTP 405/422 — the route is mounted but not
	// serving the GET contract (the unresolved-annotation regression).
	ProbeWiringBroken
	// ProbeBadPayload: HTTP 200 with an off-contract body.
	ProbeBadPayload
	// ProbeTransportError: unreachable host, timeout, or unexpected status.
	ProbeTransportError
)

func (v ProbeVerdict) String() string {
	switch v {
	case ProbeOK:
		return "ok"
	case ProbeAuthRejected:
		return "auth-rejected"
	case ProbeUnknownRoute:
		return "unknown-route"
	case ProbeWiringBroken:
		return "wiring-broken"
	case ProbeBadPayload:
		return "bad-payload"
	case ProbeTransportError:
		return "transport-error"
	}
	return fmt.Sprintf("verdict(%d)", int(v))
}

// QuotaProbe is the sanitized result of one probe. Detail never carries the
// admin key or the raw response body.
type QuotaProbe struct {
	Verdict       ProbeVerdict
	Remaining     int
	ResetSeconds  float64
	WindowSeconds float64 // 0 when the proxy does not state the window's length
	Detail        string
}

// quotaBody is the endpoint's 200 contract: a quota reading plus the echoed
// route id. Pointers distinguish "absent" from zero. KimiUsage is optional:
// older proxies, and upstreams listing no limits, leave it out. It stays raw so
// that a malformed one costs only the window length, never the reading.
type quotaBody struct {
	Remaining    *int            `json:"remaining"`
	ResetSeconds *float64        `json:"reset_seconds"`
	KimiUsage    json.RawMessage `json:"kimi_usage"`
	RouteID      string          `json:"route_id"`
}

// CheckQuotaEndpoint GETs baseURL + /quota/routes/<routeID> with the admin
// key as a Bearer token and classifies the response. A nil client gets a
// bounded default. The key is only ever sent in the Authorization header.
func CheckQuotaEndpoint(ctx context.Context, client *http.Client, baseURL, routeID, adminKey string) QuotaProbe {
	if client == nil {
		client = &http.Client{Timeout: 15 * time.Second}
	}
	url := strings.TrimRight(baseURL, "/") + quotaEndpointPath + routeID
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, url, nil)
	if err != nil {
		return QuotaProbe{Verdict: ProbeTransportError, Detail: fmt.Sprintf("invalid endpoint URL: %v", err)}
	}
	req.Header.Set("Authorization", "Bearer "+adminKey)
	req.Header.Set("Accept", "application/json")

	resp, err := client.Do(req)
	if err != nil {
		return QuotaProbe{Verdict: ProbeTransportError, Detail: fmt.Sprintf("request failed: %v", err)}
	}
	defer func() { _, _ = io.Copy(io.Discard, resp.Body); _ = resp.Body.Close() }()

	switch resp.StatusCode {
	case http.StatusOK:
		var body quotaBody
		if err := json.NewDecoder(io.LimitReader(resp.Body, 1<<20)).Decode(&body); err != nil {
			return QuotaProbe{Verdict: ProbeBadPayload, Detail: "200 body is not the quota contract (invalid JSON)"}
		}
		if body.Remaining == nil || body.ResetSeconds == nil {
			return QuotaProbe{Verdict: ProbeBadPayload, Detail: "200 body is not the quota contract (missing remaining/reset_seconds)"}
		}
		if body.RouteID != "" && body.RouteID != routeID {
			return QuotaProbe{Verdict: ProbeBadPayload, Detail: "200 body echoes a different route id"}
		}
		reset := QuotaReset{Seconds: *body.ResetSeconds, Source: "kimi", Window: body.KimiUsage}
		return QuotaProbe{Verdict: ProbeOK, Remaining: *body.Remaining, ResetSeconds: reset.Seconds, WindowSeconds: reset.windowSeconds()}
	case http.StatusUnauthorized, http.StatusForbidden:
		return QuotaProbe{Verdict: ProbeAuthRejected, Detail: fmt.Sprintf("admin credential rejected (HTTP %d)", resp.StatusCode)}
	case http.StatusNotFound:
		return QuotaProbe{Verdict: ProbeUnknownRoute, Detail: "route id not in the proxy's allowlist (HTTP 404)"}
	case http.StatusMethodNotAllowed, http.StatusUnprocessableEntity:
		return QuotaProbe{Verdict: ProbeWiringBroken, Detail: fmt.Sprintf("endpoint mounted but not serving the GET contract (HTTP %d)", resp.StatusCode)}
	default:
		return QuotaProbe{Verdict: ProbeTransportError, Detail: fmt.Sprintf("unexpected HTTP %d", resp.StatusCode)}
	}
}
