package modelaccounts

import (
	"encoding/base64"
	"encoding/json"
	"net/mail"
	"strings"
)

// applyClaudeEmails decorates only rendered native keys, including those
// whose quota is read via a merged LiteLLM credential. Profile availability
// and credential rotation do not determine the display address.
func applyClaudeEmails(accounts []Account, raw any) {
	emails, _ := raw.(map[string]any)
	if len(emails) == 0 {
		return
	}
	for i := range accounts {
		a := &accounts[i]
		if a.Provider != "anthropic" || a.Hidden || a.Superseded ||
			(a.Source != SourceNative && a.Source != SourceBoth) {
			continue
		}
		email := strings.TrimSpace(stringField(emails, a.Key))
		// Leave room for quota and reset text in Discord's 100-character name.
		_, domain, _ := strings.Cut(email, "@")
		if len(email) > 64 || !strings.Contains(domain, ".") {
			continue
		}
		addr, err := mail.ParseAddress(email)
		if err != nil || addr.Address != email {
			continue
		}
		a.Label = a.BaseLabel + " " + email
	}
}

// jwtAccountIdentity derives a stable, non-secret account identity from the
// claims of a JWT-shaped OAuth token. The claim VALUE never leaves this
// function: the returned identity is "sha256:<16 hex>" of provider-scoped
// claim material, matching the fingerprint format. The signature is never
// verified — identity here is a de-duplication hint inside one trust
// boundary (the user's own auth.json), not an authentication decision.
//
// Providers declare their identity claims in the registry
// (ProviderSpec.JWTAccountClaims): Codex keys on the chatgpt account id,
// xAI/Grok on the account claim with the standard sub claim as fallback.
// Anything unparseable yields "" — no identity, never an invented merge.
func jwtAccountIdentity(providerID string, claims []string, token string) string {
	if len(claims) == 0 {
		return ""
	}
	payload := jwtPayload(token)
	if payload == nil {
		return ""
	}
	for _, name := range claims {
		if value := claimValue(payload, name); value != "" {
			return FingerprintPrefix + keyHash("jwtacct:"+providerID+"|"+name+"|"+value)
		}
	}
	return ""
}

// jwtPayload decodes the claims segment of a JWT without verifying anything.
// Returns nil for anything that is not exactly three segments of base64url
// JSON.
func jwtPayload(token string) map[string]any {
	parts := strings.Split(token, ".")
	if len(parts) != 3 || parts[0] == "" || parts[1] == "" {
		return nil
	}
	raw, err := base64.RawURLEncoding.DecodeString(parts[1])
	if err != nil {
		return nil
	}
	var payload map[string]any
	if err := json.Unmarshal(raw, &payload); err != nil {
		return nil
	}
	return payload
}

// claimValue reads one identity claim as a string. Real-world tokens nest:
// OpenAI's codex token can carry the account id inside the
// "https://api.openai.com/auth" object, and xAI's account claim may be an
// object with an id. A string claim wins; otherwise one nesting level is
// searched for the same name, then an object claim's id/uuid member.
func claimValue(payload map[string]any, name string) string {
	if s, ok := payload[name].(string); ok {
		return strings.TrimSpace(s)
	}
	if obj, ok := payload[name].(map[string]any); ok {
		for _, member := range []string{"id", "uuid"} {
			if s, ok := obj[member].(string); ok && strings.TrimSpace(s) != "" {
				return strings.TrimSpace(s)
			}
		}
	}
	for _, value := range payload {
		obj, ok := value.(map[string]any)
		if !ok {
			continue
		}
		if s, ok := obj[name].(string); ok && strings.TrimSpace(s) != "" {
			return strings.TrimSpace(s)
		}
	}
	return ""
}
