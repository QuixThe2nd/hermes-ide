package goalwake

import "net/http"

// TurnPlan travels with a wake inside the gateway. Admission must never detach
// the turn from its same-process CAS or combine it with independent input.
type TurnPlan struct {
	IdleOnly  bool       `json:"idle_only"`
	LocalOnly bool       `json:"local_only"`
	Proxy     *ProxyPlan `json:"proxy"`
}

// ProxyPlan moves the claim to before the POST: a streamed response (or losing
// the connection while waiting for one) may race an already-started agent.
// Only the listed pre-launch API errors allow the gateway to undo the claim.
// An HTTP status alone, including an intermediary's 503, is not evidence.
type ProxyPlan struct {
	RestoreOn map[int]string `json:"restore_on"`
}

func wakeTurnPlan() *TurnPlan {
	return &TurnPlan{IdleOnly: true, LocalOnly: true, Proxy: &ProxyPlan{
		RestoreOn: proxyRejections,
	}}
}

// These Hermes OpenAI-route errors are emitted by the drain and concurrency
// admission guards, before _spawn_stream_agent. Treat everything else as
// possibly admitted, including a malformed or missing error envelope.
var proxyRejections = map[int]string{
	http.StatusServiceUnavailable: "gateway_draining",
	http.StatusTooManyRequests:    "rate_limit_exceeded",
}
