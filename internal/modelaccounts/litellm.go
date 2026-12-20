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
func litellmAccounts(in Inputs, native []Account) ([]Account, []string) {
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
	seen := map[string]int{}      // provider + fingerprint + hostfamily → index
	readable := map[string]bool{} // provider + hostfamily with a readable secret
	var masked []map[string]any
	for i, row := range rows {
		params, _ := row["litellm_params"].(map[string]any)
		if params == nil {
			continue
		}
		secret, brokered := upstreamSecret(params)
		if secret == "" {
			masked = append(masked, row)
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
		readable[provider+"\x00"+fam] = true
		identity := ""
		if spec := providerSpecByID(provider); spec != nil {
			// A LiteLLM-held JWT (e.g. an sk-...-shaped OAuth token) carries
			// the same account claims as its native twin.
			identity = jwtAccountIdentity(spec.ID, spec.JWTAccountClaims, secret)
		}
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
			identity:     identity,
		})
	}
	accounts = append(accounts, maskedRouteAccounts(masked, readable, native, in, &warnings)...)
	return accounts, warnings
}

// maskedRouteAccounts discovers accounts from /model/info rows that carry no
// readable upstream secret (production LiteLLM omits litellm_params.api_key
// and masks extra_headers.Authorization). Identity is the provider plus the
// canonical upstream base URL; every alias/route of the same deployment
// collapses to one account with a deterministic route id.
//
// A masked row produces an account ONLY when it carries a concrete upstream
// account anchor (a non-empty api_base host) AND no other source already
// covers that provider's accounts:
//   - rows with no api_base at all (production file-config direct routes)
//     are model aliases, never accounts;
//   - rows for a provider native discovery covers (at least one native
//     credential not known auth-dead) would double-count the native rows;
//   - masked BROKER routes (their caller token is hidden) can front any
//     number of upstream accounts and can never be attributed.
//
// All three degrade to warnings instead of rows.
func maskedRouteAccounts(rows []map[string]any, readable map[string]bool, native []Account, in Inputs, warnings *[]string) []Account {
	// A native credential not known auth-dead covers its provider: masked
	// LiteLLM rows for that provider can only double-count the native rows.
	nativeCovered := map[string]bool{}
	for _, acct := range native {
		if in.AccountStatus[acct.Key] == accountStatusAuthDead {
			continue
		}
		nativeCovered[acct.Provider] = true
	}

	byRoute := map[string]*Account{} // provider + hostfamily → account
	for _, row := range rows {
		params, _ := row["litellm_params"].(map[string]any)
		baseURL := strings.TrimSpace(stringField(params, "api_base"))
		model := strings.TrimSpace(stringField(params, "model"))
		brokered := maskedAuthorization(params)
		provider := resolveLiteLLMProvider("", baseURL, model, modelFamily(model), brokered)
		if provider == UnknownProviderID {
			*warnings = append(*warnings, fmt.Sprintf("litellm masked row %q: no registry match; skipped (no secret to fall back on)", stringField(row, "model_name")))
			continue
		}
		if brokered {
			// A masked broker caller token can serve any number of upstream
			// accounts; native discovery supplies their identities, so a
			// row here would double-count. Degraded, never dropped silently.
			*warnings = append(*warnings, fmt.Sprintf("litellm masked broker route %q (%s): unattributable without the upstream credential; native discovery owns these accounts", stringField(row, "model_name"), hostnameOf(baseURL)))
			continue
		}
		fam := hostFamily(baseURL)
		if fam == "" {
			// No upstream anchor at all (production file-config direct
			// routes carry neither api_base nor a credential): this is a
			// model alias, not an account.
			*warnings = append(*warnings, fmt.Sprintf("litellm masked row %q: no api_base upstream anchor; model alias, not an account", stringField(row, "model_name")))
			continue
		}
		if nativeCovered[provider] {
			*warnings = append(*warnings, fmt.Sprintf("litellm masked route %q (%s): native discovery owns %s accounts; skipped", stringField(row, "model_name"), hostnameOf(baseURL), provider))
			continue
		}
		group := provider + "\x00" + fam
		if readable[group] {
			continue // a readable row for the same deployment already owns it
		}
		routeID := routeIDOf(row)
		if routeID == "" {
			*warnings = append(*warnings, fmt.Sprintf("litellm masked row %q: no deployment id or model name; skipped", model))
			continue
		}
		if acct, dup := byRoute[group]; dup {
			// Deterministic collapse: the lexicographically smallest route
			// id wins so the account key is stable across ticks.
			if routeID < acct.Credential.RouteID {
				acct.Credential.RouteID = routeID
				acct.Key = routeAccountKey(provider, fam, routeID)
			}
			if acct.ModelHint == "" {
				acct.ModelHint = strings.TrimSpace(stringField(row, "model_name"))
			}
			continue
		}
		fp := SecretFingerprint("route:" + provider + "|" + fam)
		byRoute[group] = &Account{
			Key:          routeAccountKey(provider, fam, routeID),
			Provider:     provider,
			BaseLabel:    baseLabelFor(provider, fam),
			Source:       SourceLiteLLM,
			AuthType:     "route",
			BaseURL:      baseURL,
			HostFamily:   fam,
			Fingerprint:  fp,
			Fingerprints: []string{fp},
			Credential:   Credential{Kind: CredKindLiteLLMRoute, RouteID: routeID},
			ModelHint:    strings.TrimSpace(stringField(row, "model_name")),
		}
	}
	accounts := make([]Account, 0, len(byRoute))
	for _, acct := range byRoute {
		accounts = append(accounts, *acct)
	}
	return accounts
}

// routeAccountKey derives the stable row identity for a masked route account.
func routeAccountKey(provider, fam, routeID string) string {
	return provider + ":" + keyHash("llroute:"+provider+"|"+fam+"|"+routeID)
}

// routeIDOf picks the deployment id LiteLLM exposes, else the model name.
func routeIDOf(row map[string]any) string {
	if info, _ := row["model_info"].(map[string]any); info != nil {
		if id := strings.TrimSpace(stringField(info, "id")); id != "" {
			return id
		}
	}
	return strings.TrimSpace(stringField(row, "model_name"))
}

// maskedAuthorization reports a broker indirection whose caller token is
// present but masked — proof of a broker route without a usable secret.
func maskedAuthorization(params map[string]any) bool {
	headers, _ := params["extra_headers"].(map[string]any)
	for name := range headers {
		if strings.EqualFold(name, "Authorization") {
			return true
		}
	}
	return false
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
	if key := strings.TrimSpace(stringField(params, "api_key")); key != "" && !maskedSecret(key) {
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
		if token != "" && !maskedSecret(token) {
			return token, true
		}
	}
	return "", false
}

// maskedSecret reports a redacted credential marker ("sk-***...", "****")
// rather than a usable secret. Masked markers must never be fingerprinted
// as though they identified an account.
func maskedSecret(secret string) bool {
	return strings.Contains(secret, "*")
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
