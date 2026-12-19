package modelaccounts

import (
	"fmt"
	"strings"
)

// litellmAccounts reads upstream accounts from a LiteLLM Admin /model/info
// payload. Every model-group alias ("hermes", "hermes-opus", "ui_dev", ...)
// collapses to the account credential behind it: uniqueness is
// (provider, secret fingerprint, base_url host family), never one row per
// route. The secret may be a direct upstream key in litellm_params.api_key
// or a broker indirection in extra_headers.Authorization — either way it is
// the account key; a LiteLLM virtual/caller key is never an account.
func litellmAccounts(in Inputs) ([]Account, []string) {
	var warnings []string
	if !in.LiteLLM.Configured || in.LiteLLM.Status != liteLLMStatusOK {
		return nil, warnings
	}
	rows := modelInfoRows(in.LiteLLM.ModelInfo)
	callerFPs := map[string]bool{}
	for _, fp := range in.LiteLLM.CallerFingerprints {
		callerFPs[fp] = true
	}

	var accounts []Account
	seen := map[string]int{} // provider + fingerprint + hostfamily → index
	for i, row := range rows {
		params, _ := row["litellm_params"].(map[string]any)
		if params == nil {
			continue
		}
		secret, brokered := upstreamSecret(params)
		if secret == "" {
			continue
		}
		fp := SecretFingerprint(secret)
		if callerFPs[fp] {
			// The proxy's own caller/master key: a route credential, not an
			// upstream account.
			continue
		}
		baseURL := strings.TrimSpace(stringField(params, "api_base"))
		model := strings.TrimSpace(stringField(params, "model"))
		family := modelFamily(model)
		provider := resolveLiteLLMProvider(secret, baseURL, model, family, brokered)
		fam := hostFamily(baseURL)
		if provider == UnknownProviderID {
			warnings = append(warnings, fmt.Sprintf("litellm model_info row %d: no registry match for host %q / model %q; kept as unknown", i, hostnameOf(baseURL), model))
		}

		dedupeKey := provider + "\x00" + fp + "\x00" + fam
		modelName := strings.TrimSpace(stringField(row, "model_name"))
		if idx, dup := seen[dedupeKey]; dup {
			if accounts[idx].ModelHint == "" {
				accounts[idx].ModelHint = modelName
			}
			continue
		}
		seen[dedupeKey] = len(accounts)
		accounts = append(accounts, Account{
			Key:          provider + ":" + keyHash("llsecret:"+fp+"|"+fam),
			Provider:     provider,
			BaseLabel:    baseLabelFor(provider, fam),
			Source:       SourceLiteLLM,
			AuthType:     litellMAuthType(secret, brokered),
			BaseURL:      baseURL,
			HostFamily:   fam,
			Fingerprint:  fp,
			Fingerprints: []string{fp},
			Credential:   Credential{Kind: CredKindLiteLLM, Fingerprint: fp},
			ModelHint:    modelName,
		})
	}
	return accounts, warnings
}

// modelInfoRows tolerates both the documented {"data": [...]} envelope and
// a bare list payload.
func modelInfoRows(payload any) []map[string]any {
	var raw []any
	switch shaped := payload.(type) {
	case map[string]any:
		raw, _ = shaped["data"].([]any)
	case []any:
		raw = shaped
	}
	rows := make([]map[string]any, 0, len(raw))
	for _, item := range raw {
		if row, ok := item.(map[string]any); ok {
			rows = append(rows, row)
		}
	}
	return rows
}

// upstreamSecret extracts the account credential from one model row. Direct
// rows hold it in litellm_params.api_key; broker rows (api_base pointing at
// a relay such as .../p/anthropic) hold the caller token in
// extra_headers.Authorization. Returns (secret, brokered).
func upstreamSecret(params map[string]any) (string, bool) {
	if key := strings.TrimSpace(stringField(params, "api_key")); key != "" {
		return key, false
	}
	headers, _ := params["extra_headers"].(map[string]any)
	for name, value := range headers {
		if !strings.EqualFold(name, "Authorization") {
			continue
		}
		token := strings.TrimSpace(fmt.Sprint(value))
		if rest, ok := strings.CutPrefix(token, "Bearer "); ok {
			token = strings.TrimSpace(rest)
		}
		if token != "" {
			return token, true
		}
	}
	return "", false
}

// modelFamily is the litellm_params.model routing prefix ("anthropic" in
// "anthropic/claude-opus-4-5"), lowercased.
func modelFamily(model string) string {
	family, _, _ := strings.Cut(model, "/")
	return strings.ToLower(strings.TrimSpace(family))
}

// resolveLiteLLMProvider maps one upstream route to its display provider.
// Token shape wins (an sk-ant-oat... is Anthropic wherever it is hosted),
// then the base_url host, then the model family, then a broker path hint
// (.../p/anthropic). No match yields "unknown" — never a dropped account.
func resolveLiteLLMProvider(secret, baseURL, model, family string, brokered bool) string {
	if spec := providerByToken(secret); spec != nil {
		return spec.ID
	}
	if spec := providerByHost(hostnameOf(baseURL)); spec != nil {
		return spec.ID
	}
	// A brokered row's model family names the served model, not the
	// upstream account; the relay path ("/p/anthropic") is the real hint.
	if !brokered {
		if spec := providerByModelFamily(family); spec != nil {
			return spec.ID
		}
	}
	path := ""
	if idx := strings.Index(baseURL, "://"); idx >= 0 {
		rest := baseURL[idx+3:]
		if slash := strings.Index(rest, "/"); slash >= 0 {
			path = strings.ToLower(rest[slash:])
		}
	}
	for _, segment := range strings.FieldsFunc(path, func(r rune) bool {
		return r == '/' || r == '-' || r == '_' || r == '.'
	}) {
		if spec := providerByModelFamily(segment); spec != nil {
			return spec.ID
		}
	}
	if brokered {
		if spec := providerByModelFamily(family); spec != nil {
			return spec.ID
		}
	}
	return UnknownProviderID
}

// litellMAuthType classifies the held credential for display.
func litellMAuthType(secret string, brokered bool) string {
	if brokered {
		return "broker"
	}
	if strings.HasPrefix(secret, "sk-ant-oat") {
		return "oauth"
	}
	return "api_key"
}
