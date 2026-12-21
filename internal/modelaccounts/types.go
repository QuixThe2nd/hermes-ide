// Package modelaccounts discovers the model accounts Hermes can reach —
// through native Hermes linking (auth.json credential_pool, legacy
// providers.<slug>.tokens, .env keys) and through a LiteLLM deployment's
// Admin /model/info payload — and reconciles them into one stable,
// de-duplicated account list for the Discord Models quota wall.
//
// The package never touches the process environment, the filesystem, or the
// network: every fact arrives injected through Inputs, which makes the whole
// discovery pipeline table-testable. Raw secrets are only ever read to
// compute sha256 fingerprints; the emitted Account records carry
// reference-style credentials (pool entry, env var, store slot, or LiteLLM
// payload row) so the Python adapter resolves the usable secret at request
// time and nothing secret crosses the bridge in either direction.
package modelaccounts

// Credential kinds emitted in Account.Credential.Kind.
const (
	// CredKindInline references a credential_pool entry whose secret lives
	// inline in auth.json (access_token / agent_key). The adapter re-reads
	// the entry by ProviderSlug + EntryID at request time.
	CredKindInline = "inline"
	// CredKindEnv references an env var (source "env:<VAR>" pool rows and
	// plain .env keys). The adapter reads EnvFile (relative to HERMES_HOME)
	// and trusts the value only when its sha256 matches Fingerprint.
	CredKindEnv = "env"
	// CredKindStore references the legacy auth.json providers.<slug>.tokens
	// block. The adapter drives the existing store readers so OAuth
	// refresh-on-401 keeps working.
	CredKindStore = "store"
	// CredKindLiteLLM references a secret the LiteLLM proxy holds in its
	// /model/info payload. The adapter re-extracts it by Fingerprint from
	// the payload it fetched this tick.
	CredKindLiteLLM = "litellm"
	// CredKindLiteLLMRoute names a LiteLLM deployment whose upstream secret
	// is absent/masked in /model/info. RouteID is the deployment id (or
	// model name when no id is exposed); the adapter reads quota through
	// the proxy's read-only quota endpoint with the admin credential, so
	// no upstream secret ever crosses the bridge.
	CredKindLiteLLMRoute = "litellm_route"
)

// Source values for Account.Source.
const (
	SourceNative  = "native"
	SourceLiteLLM = "litellm"
	SourceBoth    = "native+litellm"
)

// LiteLLM source statuses (LiteLLMInputs.Status).
const (
	liteLLMStatusOK       = "ok"
	liteLLMStatusDegraded = "degraded"
)

// Credential is a reference-style handle to an account's secret. It never
// carries the secret itself.
type Credential struct {
	Kind string `json:"kind"`
	// ProviderSlug + EntryID address a credential_pool entry (inline kind).
	ProviderSlug string `json:"provider_slug,omitempty"`
	EntryID      string `json:"entry_id,omitempty"`
	// Var + EnvFile address an env value; Fingerprint must match its sha256.
	Var     string `json:"var,omitempty"`
	EnvFile string `json:"env_file,omitempty"`
	// StoreSlug addresses legacy providers.<slug>.tokens (store kind).
	StoreSlug string `json:"store_slug,omitempty"`
	// Fingerprint is "sha256:<16 hex>" of the secret when known. For the
	// litellm kind it is the lookup key back into the /model/info payload.
	Fingerprint string `json:"fingerprint,omitempty"`
	// RouteID addresses a LiteLLM deployment (litellm_route kind).
	RouteID string `json:"route_id,omitempty"`
}

// Account is one distinct linked model account — one Discord voice row.
type Account struct {
	// Key is the stable row identity: "<provider>:<16 hex>". It derives from
	// stable material (pool entry id, store slot, or secret fingerprint) so
	// Discord channel bindings survive token rotation and tick boundaries.
	Key string `json:"key"`
	// Provider is the registry id (anthropic, kimi, zai, codex, grok,
	// openai, openrouter, minimax, alibaba, copilot, actual, unknown).
	Provider string `json:"provider"`
	// ProviderSlug is the native credential_pool slug the account came from.
	ProviderSlug string `json:"provider_slug,omitempty"`
	// Label uses the rendered number or a verified Claude email in its place.
	// BaseLabel is the plain provider name. Hidden/superseded accounts
	// consume no number and carry no display email.
	Label     string `json:"label"`
	BaseLabel string `json:"base_label"`
	// Ordinal is the stable per-provider identity number (persisted,
	// retired numbers never reclaimed); 0 when unassigned. Display labels
	// renumber over rendered rows, so Ordinal is not the displayed number.
	Ordinal int `json:"ordinal"`
	// PoolLabel is the operator-facing label from the pool entry.
	PoolLabel string `json:"pool_label,omitempty"`
	// Source records which linking surfaces saw this account.
	Source   string `json:"source"`
	AuthType string `json:"auth_type,omitempty"`
	EntryID  string `json:"entry_id,omitempty"`
	BaseURL  string `json:"base_url,omitempty"`
	// HostFamily normalizes the upstream host so the same secret reachable
	// through two routes does not collapse (e.g. direct api.kimi.com vs a
	// broker proxy): registry hosts map to their domain, anything else
	// keeps its host[:port].
	HostFamily string `json:"host_family,omitempty"`
	// Fingerprint is "sha256:<16 hex>" of the account secret, or of the
	// stored secret_fingerprint material when the secret is unreadable.
	Fingerprint string `json:"fingerprint"`
	// Fingerprints lists every secret fingerprint merged into this account
	// (cross-source and identity merges), primary first.
	Fingerprints []string   `json:"fingerprints,omitempty"`
	Credential   Credential `json:"credential"`
	// LastStatus mirrors the pool entry's last_status (ok/exhausted/dead).
	LastStatus string `json:"last_status,omitempty"`
	// ModelHint is one upstream model the account serves (LiteLLM routes).
	ModelHint string `json:"model_hint,omitempty"`
	// Hidden is set when the operator hide-list (enabled_providers) hides
	// this account's provider; the adapter renders no row but keeps the
	// identity, ordinal and channel binding so unhiding re-adopts the row.
	Hidden bool `json:"hidden,omitempty"`
	// Superseded is set when the account's credential is auth-dead (its
	// quota read returned HTTP 401/403) AND a working LiteLLM-served account
	// covers the same provider. Like Hidden, the account keeps its key,
	// ordinal and channel binding in state; the adapter renders no row.
	Superseded bool `json:"superseded,omitempty"`

	// identity is the hashed upstream-account identity derived from JWT
	// claims at discovery time (see identity.go). It is bridge-internal:
	// used by the identity merge inside one Discover pass, never emitted.
	identity string
}

// Identity is the Anthropic OAuth profile identity for one credential
// fingerprint, fetched by the adapter from /api/oauth/profile.
type Identity struct {
	Fingerprint      string `json:"fingerprint"`
	AccountUUID      string `json:"account_uuid"`
	OrganizationUUID string `json:"organization_uuid,omitempty"`
}

// LiteLLMInputs carries the Admin /model/info fetch outcome. ModelInfo is
// the raw payload (a {"data": [...]} object or a bare list); Status is "ok"
// when the fetch succeeded, "degraded" when the source is configured but
// unreachable/forbidden, and "" when LiteLLM is not configured at all.
type LiteLLMInputs struct {
	Configured bool   `json:"configured"`
	Status     string `json:"status,omitempty"`
	Error      string `json:"error,omitempty"`
	ModelInfo  any    `json:"model_info,omitempty"`
	// CallerFingerprints are sha256 fingerprints of the keys used to TALK to
	// LiteLLM (admin/master/virtual keys). A model row whose upstream secret
	// matches one is the proxy's own caller key, not an account credential.
	CallerFingerprints []string `json:"caller_fingerprints,omitempty"`
}

// Inputs is the complete injected fact set for one discovery pass.
type Inputs struct {
	// AuthStore is the parsed auth.json document (credential_pool +
	// legacy providers.<slug>.tokens). May be empty.
	AuthStore map[string]any `json:"auth_store"`
	// Env holds the .env values (never the process environment).
	Env map[string]string `json:"env"`
	// EnvFiles records which HERMES_HOME-relative file each env var came
	// from (".env" default; e.g. "secrets/zai.env").
	EnvFiles map[string]string `json:"env_files,omitempty"`
	LiteLLM  LiteLLMInputs     `json:"litellm"`
	// Identities carries Anthropic profile identities by secret fingerprint.
	Identities []Identity `json:"identities,omitempty"`
	// VerifiedClaudeEmails maps native row keys to operator-verified display
	// addresses. Never used as evidence for account identity or merging.
	VerifiedClaudeEmails any `json:"verified_claude_emails,omitempty"`
	// PriorOrdinals / PriorHighWater carry the persisted ordinal bindings so
	// numbers are stable across ticks and retired numbers are never reused.
	PriorOrdinals map[string]int `json:"prior_ordinals,omitempty"`
	// PriorOrdinalsByEntry seeds ordinals from the legacy z.ai wallet state,
	// which was keyed by pool entry id rather than account key.
	PriorOrdinalsByEntry map[string]int `json:"prior_ordinals_by_entry,omitempty"`
	PriorHighWater       map[string]int `json:"prior_high_water,omitempty"`
	// PriorChannels carries the persisted account-key → channel-id bindings.
	PriorChannels map[string]string `json:"prior_channels,omitempty"`
	// LegacyChannelIDs carries config channel_ids (provider → channel id);
	// they seed the first discovered account of their provider.
	LegacyChannelIDs map[string]string `json:"legacy_channel_ids,omitempty"`
	// LegacyZaiWallets carries state zai_wallet_channels (pool entry id →
	// channel id); "legacy-env" binds via LegacyZaiEnvFingerprint.
	LegacyZaiWallets map[string]string `json:"legacy_zai_wallets,omitempty"`
	// LegacyZaiEnvFingerprint is the sha256 fingerprint of the legacy
	// secrets/zai.env ZAI_API_KEY, or "" when unreadable. Never the secret.
	LegacyZaiEnvFingerprint string `json:"legacy_zai_env_fingerprint,omitempty"`
	// EnabledProviders is the raw quota_channels.enabled_providers value
	// (map or legacy list) — an operator HIDE list only, never additive.
	EnabledProviders any `json:"enabled_providers,omitempty"`
	// AccountStatus carries the adapter's per-account-key quota-read
	// liveness ("ok" / "auth_dead"), persisted across ticks and refreshed
	// within a tick by the liveness re-run. "auth_dead" means the credential
	// itself was rejected (HTTP 401/403), never a transient failure.
	AccountStatus map[string]string `json:"account_status,omitempty"`
}

// ProbeRequest asks the adapter to fetch an Anthropic OAuth profile for one
// credential so the next pass can de-duplicate by account UUID.
type ProbeRequest struct {
	Fingerprint string     `json:"fingerprint"`
	Provider    string     `json:"provider"`
	Credential  Credential `json:"credential"`
}

// Outputs is the discovery verdict.
type Outputs struct {
	Accounts      []Account      `json:"accounts"`
	ProbeRequests []ProbeRequest `json:"probe_requests,omitempty"`
	// Ordinals / HighWater are the bindings the adapter persists verbatim.
	Ordinals  map[string]int `json:"ordinals"`
	HighWater map[string]int `json:"high_water"`
	// Channels is the account-key → Discord channel-id plan for this tick
	// (prior bindings + legacy adoptions + config channel_ids seeds). The
	// adapter persists it verbatim and creates channels only for rendered
	// accounts missing from it.
	Channels map[string]string `json:"channels,omitempty"`
	// DisplayOrder lists the rendered rows' account keys in within-group
	// wall order: provider groups contiguous (accounts are provider-sorted),
	// rows within a group in label-number order (the ordinal order
	// assignLabels numbers in). The adapter orders the GROUPS by quota
	// rank; the order inside a group is final here.
	DisplayOrder []string `json:"display_order,omitempty"`
	// LiteLLM echoes the source status (ModelInfo stripped) so the adapter
	// can record degraded sources without re-deriving them.
	LiteLLM  LiteLLMInputs `json:"litellm"`
	Warnings []string      `json:"warnings,omitempty"`
}
