package modelaccounts

import (
	"fmt"
	"sort"
	"strings"
)

// envSourcePrefix marks credential_pool entries whose secret lives in an
// env var rather than inline ("source": "env:KIMI_API_KEY").
const envSourcePrefix = "env:"

// nativeAccounts reads every account Hermes linked natively: credential_pool
// entries, legacy providers.<slug>.tokens blocks, and bare .env keys.
//
// De-duplication inside the native surface is by (provider, secret
// fingerprint): an env-seeded pool row and the bare .env var it came from
// are the same account. Pool rows win over bare env vars because their
// entry id is the stable binding identity.
func nativeAccounts(in Inputs) ([]Account, []string) {
	var accounts []Account
	var warnings []string
	seenFP := map[string]int{} // provider + fingerprint → index in accounts
	seenEnvVar := map[string]bool{}

	pool, _ := in.AuthStore["credential_pool"].(map[string]any)
	slugs := make([]string, 0, len(pool))
	for slug := range pool {
		slugs = append(slugs, slug)
	}
	sort.Strings(slugs)
	for _, slug := range slugs {
		entries, _ := pool[slug].([]any)
		for i, raw := range entries {
			entry, ok := raw.(map[string]any)
			if !ok {
				warnings = append(warnings, fmt.Sprintf("credential_pool.%s[%d] is not an object; skipped", slug, i))
				continue
			}
			acct, warning := nativePoolEntry(slug, entry, i, in)
			if warning != "" {
				warnings = append(warnings, warning)
			}
			if acct == nil {
				continue
			}
			if acct.Credential.Kind == CredKindEnv {
				seenEnvVar[acct.Credential.Var] = true
			}
			if idx, dup := seenFP[acct.Provider+"\x00"+acct.Fingerprint]; dup {
				mergeNativeDuplicate(&accounts[idx], acct)
				continue
			}
			seenFP[acct.Provider+"\x00"+acct.Fingerprint] = len(accounts)
			accounts = append(accounts, *acct)
		}
	}

	providers, _ := in.AuthStore["providers"].(map[string]any)
	storeSlugs := make([]string, 0, len(providers))
	for slug := range providers {
		storeSlugs = append(storeSlugs, slug)
	}
	sort.Strings(storeSlugs)
	for _, slug := range storeSlugs {
		block, _ := providers[slug].(map[string]any)
		tokens, _ := block["tokens"].(map[string]any)
		if tokens == nil {
			continue
		}
		access := stringField(tokens, "access_token")
		if access == "" {
			continue
		}
		spec := providerBySlug(slug)
		if spec == nil {
			spec = providerByHost(hostnameOf(stringField(block, "base_url")))
		}
		provider := UnknownProviderID
		baseURL := stringField(block, "base_url")
		if spec != nil {
			provider = spec.ID
			if baseURL == "" {
				baseURL = spec.DefaultBaseURL
			}
		}
		fp := SecretFingerprint(access)
		// Legacy store slots rotate their OAuth tokens on refresh, so the
		// stable identity is the slot itself — never the current secret.
		acct := Account{
			Key:          provider + ":" + keyHash("store:"+slug),
			Provider:     provider,
			ProviderSlug: slug,
			BaseLabel:    baseLabelFor(provider, hostFamily(baseURL)),
			Source:       SourceNative,
			AuthType:     "oauth",
			BaseURL:      baseURL,
			HostFamily:   hostFamily(baseURL),
			Fingerprint:  fp,
			Fingerprints: []string{fp},
			Credential:   Credential{Kind: CredKindStore, StoreSlug: slug},
		}
		if spec != nil {
			acct.identity = jwtAccountIdentity(spec.ID, spec.JWTAccountClaims, access)
		}
		// A pool entry holding the SAME token is the same account linked
		// twice (the live Codex finding: providers.openai-codex.tokens ==
		// credential_pool.openai-codex entry). The pool row wins: its entry
		// id is the stable binding identity.
		if idx, dup := seenFP[provider+"\x00"+fp]; dup {
			mergeNativeDuplicate(&accounts[idx], &acct)
			continue
		}
		seenFP[provider+"\x00"+fp] = len(accounts)
		accounts = append(accounts, acct)
	}

	envVars := make([]string, 0, len(in.Env))
	for name := range in.Env {
		envVars = append(envVars, name)
	}
	sort.Strings(envVars)
	for _, name := range envVars {
		value := strings.TrimSpace(in.Env[name])
		if value == "" {
			continue
		}
		spec := providerByEnvVar(name)
		if spec == nil || seenEnvVar[name] {
			// Either not a model credential, or already represented by an
			// env-seeded pool row (the pool row carries the stable entry id).
			continue
		}
		fp := SecretFingerprint(value)
		if _, dup := seenFP[spec.ID+"\x00"+fp]; dup {
			continue
		}
		seenFP[spec.ID+"\x00"+fp] = len(accounts)
		envFile := strings.TrimSpace(in.EnvFiles[name])
		if envFile == "" {
			envFile = ".env"
		}
		accounts = append(accounts, Account{
			Key:          spec.ID + ":" + keyHash("envsecret:"+fp),
			Provider:     spec.ID,
			BaseLabel:    spec.Label,
			Source:       SourceNative,
			AuthType:     "api_key",
			BaseURL:      spec.DefaultBaseURL,
			HostFamily:   hostFamily(spec.DefaultBaseURL),
			Fingerprint:  fp,
			Fingerprints: []string{fp},
			Credential:   Credential{Kind: CredKindEnv, Var: name, EnvFile: envFile, Fingerprint: fp},
			identity:     jwtAccountIdentity(spec.ID, spec.JWTAccountClaims, value),
		})
	}
	return accounts, warnings
}

// nativePoolEntry converts one credential_pool row into an account. A nil
// account means the row carries no credential material at all.
func nativePoolEntry(slug string, entry map[string]any, index int, in Inputs) (*Account, string) {
	entryID := strings.TrimSpace(stringField(entry, "id"))
	if entryID == "" {
		return nil, fmt.Sprintf("credential_pool.%s[%d] has no id; skipped (unstable binding identity)", slug, index)
	}

	spec := providerBySlug(slug)
	baseURL := strings.TrimSpace(stringField(entry, "base_url"))
	if spec == nil {
		spec = providerByHost(hostnameOf(baseURL))
	}
	provider := ""
	if spec != nil {
		provider = spec.ID
	} else {
		// Unknown pool provider: keep the slug as the provider name so the
		// row still groups and sorts; it just cannot probe.
		provider = slug
	}

	token := strings.TrimSpace(stringField(entry, "access_token"))
	if token == "" {
		token = strings.TrimSpace(stringField(entry, "agent_key"))
	}
	storedFP := strings.TrimSpace(stringField(entry, "secret_fingerprint"))
	source := strings.TrimSpace(stringField(entry, "source"))

	var cred Credential
	var fp string
	switch {
	case token != "":
		fp = SecretFingerprint(token)
		cred = Credential{Kind: CredKindInline, ProviderSlug: slug, EntryID: entryID, Fingerprint: fp}
	case strings.HasPrefix(source, envSourcePrefix):
		varName := strings.TrimSpace(strings.TrimPrefix(source, envSourcePrefix))
		if varName == "" || !validStoredFingerprint(storedFP) {
			return nil, fmt.Sprintf("credential_pool.%s entry %s: env source without a usable secret_fingerprint; skipped", slug, entryID)
		}
		// The stored fingerprint is the account identity. The adapter
		// re-reads the env value at request time and trusts it only when
		// the digest still matches (mismatch = unreadable, non-destructive).
		fp = storedFP
		cred = Credential{Kind: CredKindEnv, Var: varName, EnvFile: ".env", Fingerprint: storedFP}
	default:
		return nil, fmt.Sprintf("credential_pool.%s entry %s: no inline token or env source; skipped", slug, entryID)
	}

	keyMaterial := "pool:" + slug + ":" + entryID
	if cred.Kind == CredKindEnv {
		// Env-seeded rows re-materialize with fresh pool ids whenever the
		// pool is rebuilt; the fingerprint is the durable identity.
		keyMaterial = "envsecret:" + fp
	}
	acct := &Account{
		Key:          provider + ":" + keyHash(keyMaterial),
		Provider:     provider,
		ProviderSlug: slug,
		PoolLabel:    strings.TrimSpace(stringField(entry, "label")),
		BaseLabel:    baseLabelFor(provider, hostFamily(baseURL)),
		Source:       SourceNative,
		AuthType:     strings.TrimSpace(stringField(entry, "auth_type")),
		EntryID:      entryID,
		BaseURL:      baseURL,
		HostFamily:   hostFamily(baseURL),
		Fingerprint:  fp,
		Fingerprints: []string{fp},
		Credential:   cred,
		LastStatus:   strings.TrimSpace(stringField(entry, "last_status")),
	}
	if spec != nil && token != "" {
		acct.identity = jwtAccountIdentity(spec.ID, spec.JWTAccountClaims, token)
	}
	return acct, ""
}

// mergeNativeDuplicate folds a second native account with the same
// (provider, fingerprint) into the first. The surviving record keeps its
// key and credential; only provenance widens.
func mergeNativeDuplicate(dst *Account, src *Account) {
	if dst.PoolLabel == "" {
		dst.PoolLabel = src.PoolLabel
	}
	if dst.EntryID == "" {
		dst.EntryID = src.EntryID
	}
	if dst.BaseURL == "" {
		dst.BaseURL = src.BaseURL
		dst.HostFamily = src.HostFamily
	}
	if dst.LastStatus == "" {
		dst.LastStatus = src.LastStatus
	}
	if dst.identity == "" {
		dst.identity = src.identity
	}
}

// stringField reads a string map value without trusting the payload shape.
func stringField(m map[string]any, key string) string {
	value, _ := m[key].(string)
	return value
}
