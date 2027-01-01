package modelaccounts

import (
	"strings"
	"testing"
)

// --- helpers ---------------------------------------------------------------

func poolEntry(fields map[string]any) map[string]any {
	return fields
}

func authStore(pool, providers map[string]any) map[string]any {
	doc := map[string]any{}
	if pool != nil {
		doc["credential_pool"] = pool
	}
	if providers != nil {
		doc["providers"] = providers
	}
	return doc
}

func litellmRow(modelName string, params map[string]any) map[string]any {
	return map[string]any{"model_name": modelName, "litellm_params": params}
}

func accountByKey(out Outputs, key string) *Account {
	for i := range out.Accounts {
		if out.Accounts[i].Key == key {
			return &out.Accounts[i]
		}
	}
	return nil
}

func accountsForProvider(out Outputs, provider string) []Account {
	var found []Account
	for _, acct := range out.Accounts {
		if acct.Provider == provider {
			found = append(found, acct)
		}
	}
	return found
}

// --- store slots ------------------------------------------------------------

// A legacy providers.<slug>.tokens slot rotates its OAuth secret on refresh;
// the row identity must be the slot, never the current secret.
func TestStoreSlotIdentitySurvivesRotation(t *testing.T) {
	doc := func(token string) map[string]any {
		return authStore(nil, map[string]any{
			"openai": map[string]any{
				"tokens":   map[string]any{"access_token": token},
				"base_url": "https://api.openai.com/v1",
			},
		})
	}
	first := Discover(Inputs{AuthStore: doc("tok-a"), Env: map[string]string{}})
	second := Discover(Inputs{AuthStore: doc("tok-b"), Env: map[string]string{}})

	if len(first.Accounts) != 1 || len(second.Accounts) != 1 {
		t.Fatalf("expected one account per pass, got %d / %d", len(first.Accounts), len(second.Accounts))
	}
	a, b := first.Accounts[0], second.Accounts[0]
	if a.Key != b.Key {
		t.Fatalf("rotated secret changed row identity: %q vs %q", a.Key, b.Key)
	}
	if !strings.HasPrefix(a.Key, "openai:") {
		t.Fatalf("key not provider-scoped: %q", a.Key)
	}
	if a.Credential.Kind != CredKindStore || a.Credential.StoreSlug != "openai" {
		t.Fatalf("credential = %+v, want store slot openai", a.Credential)
	}
	if a.Fingerprint == b.Fingerprint {
		t.Fatal("fingerprint must track the current secret even though the key does not")
	}
}

// --- native de-duplication ---------------------------------------------------

// The same secret linked twice (inline pool row + bare .env var) is one
// account; the pool row wins because its entry id is the stable binding.
func TestEnvAndPoolDuplicateCollapses(t *testing.T) {
	out := Discover(Inputs{
		AuthStore: authStore(map[string]any{
			"anthropic": []any{poolEntry(map[string]any{
				"id":           "claude-main",
				"access_token": "sk-ant-shared",
			})},
		}, nil),
		Env: map[string]string{
			"ANTHROPIC_API_KEY": "sk-ant-shared",
			"ANTHROPIC_TOKEN":   "sk-ant-second",
		},
	})

	anthropic := accountsForProvider(out, "anthropic")
	if len(anthropic) != 2 {
		t.Fatalf("expected 2 anthropic accounts, got %d: %+v", len(anthropic), out.Accounts)
	}
	var shared, second *Account
	for i := range anthropic {
		switch anthropic[i].Fingerprint {
		case SecretFingerprint("sk-ant-shared"):
			shared = &anthropic[i]
		case SecretFingerprint("sk-ant-second"):
			second = &anthropic[i]
		}
	}
	if shared == nil || second == nil {
		t.Fatalf("missing expected fingerprints in %+v", anthropic)
	}
	if shared.Credential.Kind != CredKindInline || shared.Credential.EntryID != "claude-main" {
		t.Fatalf("pool row should own the shared account, got %+v", shared.Credential)
	}
	if second.Credential.Kind != CredKindEnv || second.Credential.Var != "ANTHROPIC_TOKEN" {
		t.Fatalf("second account credential = %+v, want env ANTHROPIC_TOKEN", second.Credential)
	}
	// Two accounts of one provider carry numbered labels.
	if shared.Label == shared.BaseLabel || second.Label == second.BaseLabel {
		t.Fatalf("numbered labels expected, got %q / %q", shared.Label, second.Label)
	}
	if shared.Label == second.Label {
		t.Fatalf("duplicate labels %q", shared.Label)
	}
}

// --- env-source pool rows ----------------------------------------------------

// An env-seeded pool row keeps the recorded fingerprint as identity even
// when the live env value drifted; the adapter decides readability.
func TestEnvSourcePoolRowKeepsStoredFingerprint(t *testing.T) {
	stored := SecretFingerprint("orig-secret")
	out := Discover(Inputs{
		AuthStore: authStore(map[string]any{
			"kimi": []any{poolEntry(map[string]any{
				"id":                 "kimi-1",
				"source":             "env:KIMI_API_KEY",
				"secret_fingerprint": stored,
				"label":              "Kimi For Coding",
				"base_url":           "https://api.kimi.com/coding/v1",
			})},
		}, nil),
		Env: map[string]string{"KIMI_API_KEY": "drifted-value"},
	})

	if len(out.Accounts) != 1 {
		t.Fatalf("expected the drifted account to survive, got %+v", out.Accounts)
	}
	acct := out.Accounts[0]
	if acct.Fingerprint != stored {
		t.Fatalf("fingerprint = %q, want stored %q", acct.Fingerprint, stored)
	}
	if acct.Credential.Kind != CredKindEnv || acct.Credential.Var != "KIMI_API_KEY" {
		t.Fatalf("credential = %+v", acct.Credential)
	}
	if acct.EntryID != "kimi-1" || !strings.HasPrefix(acct.Key, "kimi:") {
		t.Fatalf("key/entry mismatch: %q / %q", acct.Key, acct.EntryID)
	}
	// The env var is represented by the pool row: no second bare-env account.
	if n := len(accountsForProvider(out, "kimi")); n != 1 {
		t.Fatalf("env var double-counted: %d kimi accounts", n)
	}
}

// An env-source row without a recorded fingerprint cannot be identified; it
// is skipped with a warning rather than guessed.
func TestEnvSourcePoolRowWithoutFingerprintSkipped(t *testing.T) {
	out := Discover(Inputs{
		AuthStore: authStore(map[string]any{
			"kimi": []any{poolEntry(map[string]any{
				"id":     "kimi-1",
				"source": "env:KIMI_API_KEY",
			})},
		}, nil),
		Env: map[string]string{"KIMI_API_KEY": "live-value"},
	})
	// The bare env var still yields an account (different identity path).
	if len(accountsForProvider(out, "kimi")) != 1 {
		t.Fatalf("expected exactly the bare-env kimi account, got %+v", out.Accounts)
	}
	found := false
	for _, w := range out.Warnings {
		if strings.Contains(w, "kimi-1") {
			found = true
		}
	}
	if !found {
		t.Fatalf("expected a warning naming the skipped entry, got %v", out.Warnings)
	}
}

// --- LiteLLM surface ----------------------------------------------------------

// Model-group aliases collapse to the account behind them; the proxy's own
// caller key is never an account.
func TestLiteLLMAliasesCollapseAndCallerKeySkipped(t *testing.T) {
	accountSecret := "sk-ant-oatABC"
	callerSecret := "sk-litellm-master"
	out := Discover(Inputs{
		Env: map[string]string{},
		LiteLLM: LiteLLMInputs{
			Configured: true,
			Status:     liteLLMStatusOK,
			ModelInfo: map[string]any{"data": []any{
				litellmRow("hermes", map[string]any{
					"model":    "anthropic/claude-opus-4-5",
					"api_base": "https://api.anthropic.com",
					"api_key":  accountSecret,
				}),
				litellmRow("hermes-opus", map[string]any{
					"model":    "anthropic/claude-opus-4-5",
					"api_base": "https://api.anthropic.com",
					"api_key":  accountSecret,
				}),
				litellmRow("self", map[string]any{
					"model":   "anthropic/claude-haiku-4-5",
					"api_key": callerSecret,
				}),
			}},
			CallerFingerprints: []string{SecretFingerprint(callerSecret)},
		},
	})
	if len(out.Accounts) != 1 {
		t.Fatalf("aliases and caller keys must collapse to one account, got %+v", out.Accounts)
	}
	acct := out.Accounts[0]
	if acct.Provider != "anthropic" || acct.Source != SourceLiteLLM {
		t.Fatalf("account = %+v", acct)
	}
	if acct.Credential.Kind != CredKindLiteLLM || acct.Credential.Fingerprint != SecretFingerprint(accountSecret) {
		t.Fatalf("credential = %+v", acct.Credential)
	}
	if acct.AuthType != "oauth" {
		t.Fatalf("sk-ant-oat secret must classify as oauth, got %q", acct.AuthType)
	}
	if acct.ModelHint == "" {
		t.Fatal("model hint should name one served model")
	}
}

// Production LiteLLM omits litellm_params.api_key and masks
// extra_headers.Authorization: the route identity (provider + canonical
// base URL + deployment id) is the account, never a hashed masked marker.
func TestLiteLLMMaskedRowsDiscoverRouteAccount(t *testing.T) {
	out := Discover(Inputs{
		Env: map[string]string{},
		LiteLLM: LiteLLMInputs{
			Configured: true,
			Status:     liteLLMStatusOK,
			ModelInfo: map[string]any{"data": []any{
				map[string]any{
					"model_name": "kimi-for-coding",
					"model_info": map[string]any{"id": "deploy-b"},
					"litellm_params": map[string]any{
						"model":    "kimi/kimi-for-coding",
						"api_base": "https://api.kimi.com/coding/v1",
					},
				},
				map[string]any{
					"model_name": "claude-kimi-k3",
					"model_info": map[string]any{"id": "deploy-a"},
					"litellm_params": map[string]any{
						"model":    "kimi/kimi-k2",
						"api_base": "https://api.kimi.com/coding",
					},
				},
			}},
		},
	})
	if len(out.Accounts) != 1 {
		t.Fatalf("masked aliases of one deployment must collapse to one account, got %+v", out.Accounts)
	}
	acct := out.Accounts[0]
	if acct.Provider != "kimi" || acct.Source != SourceLiteLLM || acct.AuthType != "route" {
		t.Fatalf("account = %+v", acct)
	}
	if acct.Credential.Kind != CredKindLiteLLMRoute || acct.Credential.RouteID != "deploy-a" {
		t.Fatalf("route credential must pick the deterministic smallest route id, got %+v", acct.Credential)
	}
	if acct.Fingerprint == SecretFingerprint("") || acct.Key == "" {
		t.Fatalf("route account needs a stable synthetic identity, got %+v", acct)
	}
}

// A masked broker caller token can front any number of upstream accounts;
// it degrades to a warning rather than double-counting native accounts.
func TestLiteLLMMaskedBrokerRouteUnattributed(t *testing.T) {
	out := Discover(Inputs{
		Env: map[string]string{"ANTHROPIC_API_KEY": "sk-ant-native"},
		LiteLLM: LiteLLMInputs{
			Configured: true,
			Status:     liteLLMStatusOK,
			ModelInfo: map[string]any{"data": []any{
				litellmRow("broker-claude", map[string]any{
					"model":    "anthropic/claude-opus-4-5",
					"api_base": "https://relay.internal/p/anthropic",
					"extra_headers": map[string]any{
						"Authorization": "Bearer sk-****abcd",
					},
				}),
			}},
		},
	})
	if len(out.Accounts) != 1 || out.Accounts[0].Source != SourceNative {
		t.Fatalf("masked broker route must not add a row, got %+v", out.Accounts)
	}
	found := false
	for _, w := range out.Warnings {
		if strings.Contains(w, "unattributable") {
			found = true
		}
	}
	if !found {
		t.Fatalf("masked broker route must surface a warning, got %v", out.Warnings)
	}
}

// A masked api_key marker is never fingerprinted as an account secret; the
// row falls back to route identity. And a masked Anthropic route never
// produces an identity probe the adapter cannot resolve.
func TestLiteLLMMaskedSecretMarkerNeverFingerprinted(t *testing.T) {
	out := Discover(Inputs{
		Env: map[string]string{},
		LiteLLM: LiteLLMInputs{
			Configured: true,
			Status:     liteLLMStatusOK,
			ModelInfo: map[string]any{"data": []any{
				litellmRow("claude-direct", map[string]any{
					"model":    "anthropic/claude-opus-4-5",
					"api_base": "https://api.anthropic.com",
					"api_key":  "sk-ant-****masked",
				}),
			}},
		},
	})
	if len(out.Accounts) != 1 {
		t.Fatalf("masked api_key row must still yield one route account, got %+v", out.Accounts)
	}
	if out.Accounts[0].Credential.Kind != CredKindLiteLLMRoute {
		t.Fatalf("masked marker must not become a litellm secret credential, got %+v", out.Accounts[0].Credential)
	}
	if len(out.ProbeRequests) != 0 {
		t.Fatalf("route credentials are unresolvable for probes, got %+v", out.ProbeRequests)
	}
}

// A readable secret for the same provider + base wins over masked routes of
// the same deployment — no duplicate rows.
func TestLiteLLMReadableAccountShadowsMaskedRoutes(t *testing.T) {
	out := Discover(Inputs{
		Env: map[string]string{},
		LiteLLM: LiteLLMInputs{
			Configured: true,
			Status:     liteLLMStatusOK,
			ModelInfo: map[string]any{"data": []any{
				litellmRow("kimi-readable", map[string]any{
					"model":    "kimi/kimi-for-coding",
					"api_base": "https://api.kimi.com/coding/v1",
					"api_key":  "sk-kimi-READABLE",
				}),
				litellmRow("kimi-masked", map[string]any{
					"model":    "kimi/kimi-k2",
					"api_base": "https://api.kimi.com/coding",
				}),
			}},
		},
	})
	if len(out.Accounts) != 1 {
		t.Fatalf("masked route of a readable deployment must not duplicate, got %+v", out.Accounts)
	}
	if out.Accounts[0].Credential.Kind != CredKindLiteLLM {
		t.Fatalf("the readable credential keeps the account, got %+v", out.Accounts[0].Credential)
	}
}

// --- masked-row account anchors + auth-dead supersede (live finding 2026-12-20) ---

// Production file-config direct routes carry NO api_base, NO api_key and no
// extra_headers: there is no upstream account identity at all. Such a row is
// a model alias, never an account — this is the live phantom 4th Claude row.
func TestMaskedRowWithoutUpstreamAnchorNeverAnAccount(t *testing.T) {
	out := Discover(Inputs{
		Env: map[string]string{},
		LiteLLM: LiteLLMInputs{
			Configured: true,
			Status:     liteLLMStatusOK,
			ModelInfo: map[string]any{"data": []any{
				map[string]any{
					"model_name": "anthropic/claude-opus-4-8",
					"model_info": map[string]any{"id": "file-route-1", "db_model": false},
					"litellm_params": map[string]any{
						"model": "anthropic/claude-opus-4-8",
					},
				},
				map[string]any{
					"model_name": "anthropic/claude-sonnet-4-8",
					"model_info": map[string]any{"id": "file-route-2", "db_model": false},
					"litellm_params": map[string]any{
						"model": "anthropic/claude-sonnet-4-8",
					},
				},
			}},
		},
	})
	if len(out.Accounts) != 0 {
		t.Fatalf("credential-less rows without api_base are model aliases, not accounts, got %+v", out.Accounts)
	}
	found := false
	for _, w := range out.Warnings {
		if strings.Contains(w, "model alias") {
			found = true
		}
	}
	if !found {
		t.Fatalf("alias rows must degrade with a warning, got %v", out.Warnings)
	}
}

// A masked LiteLLM route for a provider whose accounts native discovery
// already covers can only double-count them; it degrades to a warning.
func TestMaskedRouteDegradesWhenNativeDiscoveryCoversProvider(t *testing.T) {
	out := Discover(Inputs{
		Env: map[string]string{"ANTHROPIC_API_KEY": "sk-ant-native-one"},
		LiteLLM: LiteLLMInputs{
			Configured: true,
			Status:     liteLLMStatusOK,
			ModelInfo: map[string]any{"data": []any{
				map[string]any{
					"model_name": "claude-via-litellm",
					"model_info": map[string]any{"id": "deploy-claude"},
					"litellm_params": map[string]any{
						"model":    "anthropic/claude-opus-4-5",
						"api_base": "https://api.anthropic.com",
					},
				},
			}},
		},
	})
	if len(out.Accounts) != 1 || out.Accounts[0].Source != SourceNative {
		t.Fatalf("native-covered masked route must not add a row, got %+v", out.Accounts)
	}
	found := false
	for _, w := range out.Warnings {
		if strings.Contains(w, "native discovery owns") {
			found = true
		}
	}
	if !found {
		t.Fatalf("covered masked route must surface a warning, got %v", out.Warnings)
	}
}

// ...unless the native credential is proven auth-dead: then the LiteLLM
// route is the only working path to the provider and keeps its row.
func TestMaskedRouteKeptWhenNativeCredentialAuthDead(t *testing.T) {
	deadKey := "sk-kimi-DEADKEY"
	nativeKey := "kimi:" + keyHash("envsecret:"+SecretFingerprint(deadKey))
	out := Discover(Inputs{
		Env:           map[string]string{"KIMI_API_KEY": deadKey},
		AccountStatus: map[string]string{nativeKey: accountStatusAuthDead},
		LiteLLM: LiteLLMInputs{
			Configured: true,
			Status:     liteLLMStatusOK,
			ModelInfo: map[string]any{"data": []any{
				map[string]any{
					"model_name": "hermes-kimi",
					"model_info": map[string]any{"id": "kimi-deploy-1"},
					"litellm_params": map[string]any{
						"model":    "kimi/kimi-for-coding",
						"api_base": "https://api.kimi.com/coding/v1",
					},
				},
			}},
		},
	})
	kimi := accountsForProvider(out, "kimi")
	if len(kimi) != 2 {
		t.Fatalf("auth-dead native + masked route = 2 kimi accounts, got %+v", kimi)
	}
	native := accountByKey(out, nativeKey)
	if native == nil {
		t.Fatalf("native kimi account missing from %+v", out.Accounts)
	}
	if native.Superseded {
		t.Fatal("native account is superseded only once the litellm row is proven working")
	}
}

// The auth-dead native row stops rendering once a LiteLLM-served row for the
// same provider reads OK: the account keeps key, ordinal and channel binding
// in state but is flagged superseded (no channel deletion, no duplicate row).
func TestAuthDeadNativeSupersededByWorkingLiteLLMRoute(t *testing.T) {
	deadKey := "sk-kimi-DEADKEY"
	nativeKey := "kimi:" + keyHash("envsecret:"+SecretFingerprint(deadKey))
	routeKey := routeAccountKey("kimi", hostFamily("https://api.kimi.com/coding/v1"), "kimi-deploy-1")
	out := Discover(Inputs{
		Env: map[string]string{"KIMI_API_KEY": deadKey},
		AccountStatus: map[string]string{
			nativeKey: accountStatusAuthDead,
			routeKey:  accountStatusOK,
		},
		LiteLLM: LiteLLMInputs{
			Configured: true,
			Status:     liteLLMStatusOK,
			ModelInfo: map[string]any{"data": []any{
				map[string]any{
					"model_name": "hermes-kimi",
					"model_info": map[string]any{"id": "kimi-deploy-1"},
					"litellm_params": map[string]any{
						"model":    "kimi/kimi-for-coding",
						"api_base": "https://api.kimi.com/coding/v1",
					},
				},
			}},
		},
	})
	native := accountByKey(out, nativeKey)
	if native == nil || !native.Superseded {
		t.Fatalf("auth-dead native account must be superseded by the working litellm row, got %+v", native)
	}
	route := accountByKey(out, routeKey)
	if route == nil || route.Superseded {
		t.Fatalf("working litellm route keeps its row, got %+v", route)
	}
	found := false
	for _, w := range out.Warnings {
		if strings.Contains(w, "superseded") {
			found = true
		}
	}
	if !found {
		t.Fatalf("supersede must surface a warning, got %v", out.Warnings)
	}
}

// If the LiteLLM row is not proven working, the auth-dead native row keeps
// rendering with its own error — nothing is hidden when nothing works.
func TestAuthDeadNativeStaysRenderedWhenLiteLLMRowNotWorking(t *testing.T) {
	deadKey := "sk-kimi-DEADKEY"
	nativeKey := "kimi:" + keyHash("envsecret:"+SecretFingerprint(deadKey))
	out := Discover(Inputs{
		Env:           map[string]string{"KIMI_API_KEY": deadKey},
		AccountStatus: map[string]string{nativeKey: accountStatusAuthDead},
		LiteLLM: LiteLLMInputs{
			Configured: true,
			Status:     liteLLMStatusOK,
			ModelInfo: map[string]any{"data": []any{
				map[string]any{
					"model_name": "hermes-kimi",
					"model_info": map[string]any{"id": "kimi-deploy-1"},
					"litellm_params": map[string]any{
						"model":    "kimi/kimi-for-coding",
						"api_base": "https://api.kimi.com/coding/v1",
					},
				},
			}},
		},
	})
	native := accountByKey(out, nativeKey)
	if native == nil || native.Superseded {
		t.Fatalf("native row must stay rendered while no working litellm row exists, got %+v", native)
	}
}

// --- display labels -----------------------------------------------------------

// Display numbers count only rendered rows: a superseded (auth-dead) native
// account keeps its key, ordinal and channel binding in state but never
// consumes a number, so the single working Kimi row shows the bare provider
// name while three rendered Claude rows number 1..3 in stable order.
func TestLabelsNumberOnlyRenderedRows(t *testing.T) {
	deadKey := "sk-kimi-DEADKEY"
	nativeKimiKey := "kimi:" + keyHash("pool:kimi:k-dead")
	routeKey := routeAccountKey("kimi", hostFamily("https://api.kimi.com/coding/v1"), "kimi-deploy-1")
	out := Discover(Inputs{
		AuthStore: authStore(map[string]any{
			"kimi": []any{poolEntry(map[string]any{"id": "k-dead", "access_token": deadKey})},
			"anthropic": []any{
				poolEntry(map[string]any{"id": "c1", "access_token": "sk-ant-one"}),
				poolEntry(map[string]any{"id": "c2", "access_token": "sk-ant-two"}),
				poolEntry(map[string]any{"id": "c3", "access_token": "sk-ant-three"}),
			},
			"openai-codex": []any{poolEntry(map[string]any{"id": "cx1", "access_token": "codex-tok"})},
		}, nil),
		Env: map[string]string{},
		AccountStatus: map[string]string{
			nativeKimiKey: accountStatusAuthDead,
			routeKey:      accountStatusOK,
		},
		LiteLLM: LiteLLMInputs{
			Configured: true,
			Status:     liteLLMStatusOK,
			ModelInfo: map[string]any{"data": []any{
				map[string]any{
					"model_name": "hermes-kimi",
					"model_info": map[string]any{"id": "kimi-deploy-1"},
					"litellm_params": map[string]any{
						"model":    "kimi/kimi-for-coding",
						"api_base": "https://api.kimi.com/coding/v1",
					},
				},
			}},
		},
	})

	// Kimi: the auth-dead native row is superseded and never consumes a
	// number, so the single rendered row is the bare provider name.
	nativeKimi := accountByKey(out, nativeKimiKey)
	if nativeKimi == nil || !nativeKimi.Superseded {
		t.Fatalf("auth-dead native kimi must stay in state as superseded, got %+v", nativeKimi)
	}
	route := accountByKey(out, routeKey)
	if route == nil || route.Superseded {
		t.Fatalf("working litellm kimi row must stay rendered, got %+v", route)
	}
	if route.Label != "Kimi" {
		t.Fatalf("single rendered kimi row must be unnumbered, got %q", route.Label)
	}

	// Claude: three rendered rows number 1..3 — no gaps, no duplicates.
	claude := accountsForProvider(out, "anthropic")
	if len(claude) != 3 {
		t.Fatalf("expected 3 claude accounts, got %d: %+v", len(claude), out.Accounts)
	}
	seen := map[string]bool{}
	for _, acct := range claude {
		if !strings.HasPrefix(acct.Label, "Claude ") {
			t.Fatalf("three rendered claude rows must be numbered, got %q", acct.Label)
		}
		if seen[acct.Label] {
			t.Fatalf("duplicate claude label %q", acct.Label)
		}
		seen[acct.Label] = true
	}
	for _, want := range []string{"Claude 1", "Claude 2", "Claude 3"} {
		if !seen[want] {
			t.Fatalf("missing label %q, got %v", want, seen)
		}
	}

	// Codex: a single rendered row shows the bare provider name.
	codex := accountsForProvider(out, "codex")
	if len(codex) != 1 {
		t.Fatalf("expected 1 codex account, got %d", len(codex))
	}
	if codex[0].Label != "Codex" {
		t.Fatalf("single codex row must be unnumbered, got %q", codex[0].Label)
	}
}


// A broker route holds the caller token in extra_headers.Authorization; the
// upstream provider comes from the path hint when host and family miss.
func TestLiteLLMBrokerRoute(t *testing.T) {
	out := Discover(Inputs{
		Env: map[string]string{},
		LiteLLM: LiteLLMInputs{
			Configured: true,
			Status:     liteLLMStatusOK,
			ModelInfo: []any{
				litellmRow("relay", map[string]any{
					"model":         "openai/gpt-4.1",
					"api_base":      "http://127.0.0.1:8317/p/anthropic",
					"extra_headers": map[string]any{"Authorization": "Bearer tok-broker"},
				}),
			},
		},
	})
	if len(out.Accounts) != 1 {
		t.Fatalf("broker row must yield an account, got %+v", out.Accounts)
	}
	acct := out.Accounts[0]
	if acct.Provider != "anthropic" {
		t.Fatalf("broker path hint lost: provider %q", acct.Provider)
	}
	if acct.AuthType != "broker" {
		t.Fatalf("auth_type = %q, want broker", acct.AuthType)
	}
	if acct.Fingerprint != SecretFingerprint("tok-broker") {
		t.Fatalf("fingerprint = %q", acct.Fingerprint)
	}
	// Unknown hosts keep host:port so two distinct proxies never merge.
	if acct.HostFamily != "127.0.0.1:8317" {
		t.Fatalf("host family = %q", acct.HostFamily)
	}
}

// An unresolvable route stays in the output as an unknown account with a
// warning — a dropped account is a silently missing Discord row.
func TestLiteLLMUnknownProviderKept(t *testing.T) {
	out := Discover(Inputs{
		Env: map[string]string{},
		LiteLLM: LiteLLMInputs{
			Configured: true,
			Status:     liteLLMStatusOK,
			ModelInfo: []any{
				litellmRow("mystery", map[string]any{
					"model":    "foo/bar",
					"api_base": "http://10.0.0.5:9000/v1",
					"api_key":  "opaque-token",
				}),
			},
		},
	})
	if len(out.Accounts) != 1 || out.Accounts[0].Provider != UnknownProviderID {
		t.Fatalf("unknown route must stay visible, got %+v", out.Accounts)
	}
	if len(out.Warnings) == 0 {
		t.Fatal("unknown provider should raise a warning")
	}
}

// A degraded LiteLLM source never blocks the native surface.
func TestLiteLLMDegradedKeepsNativeAccounts(t *testing.T) {
	out := Discover(Inputs{
		Env: map[string]string{"ANTHROPIC_API_KEY": "sk-ant-native"},
		LiteLLM: LiteLLMInputs{
			Configured: true,
			Status:     liteLLMStatusDegraded,
			Error:      "admin /model/info: 403 forbidden",
			ModelInfo:  "not-json-anymore",
		},
	})
	if len(out.Accounts) != 1 || out.Accounts[0].Source != SourceNative {
		t.Fatalf("native accounts must survive a degraded LiteLLM, got %+v", out.Accounts)
	}
	if out.LiteLLM.Status != liteLLMStatusDegraded || out.LiteLLM.Error == "" {
		t.Fatalf("litellm echo lost the degraded status: %+v", out.LiteLLM)
	}
	if out.LiteLLM.ModelInfo != nil {
		t.Fatal("litellm echo must strip the raw payload")
	}
}

// --- cross-source and identity merges -----------------------------------------

// Same secret in both surfaces is one account; the native row survives.
func TestCrossSourceMergeKeepsNativeKey(t *testing.T) {
	secret := "sk-ant-oatAAA"
	out := Discover(Inputs{
		AuthStore: authStore(map[string]any{
			"anthropic": []any{poolEntry(map[string]any{
				"id":           "claude-1",
				"access_token": secret,
			})},
		}, nil),
		Env: map[string]string{},
		LiteLLM: LiteLLMInputs{
			Configured: true,
			Status:     liteLLMStatusOK,
			ModelInfo: []any{
				litellmRow("hermes", map[string]any{
					"model":    "anthropic/claude-opus-4-5",
					"api_base": "https://api.anthropic.com",
					"api_key":  secret,
				}),
			},
		},
	})
	anthropic := accountsForProvider(out, "anthropic")
	if len(anthropic) != 1 {
		t.Fatalf("cross-source duplicate must merge, got %+v", anthropic)
	}
	acct := anthropic[0]
	if acct.Source != SourceBoth {
		t.Fatalf("source = %q, want %q", acct.Source, SourceBoth)
	}
	if acct.EntryID != "claude-1" {
		t.Fatalf("native row identity lost: %+v", acct)
	}
	if acct.ModelHint == "" {
		t.Fatal("litellm model hint should survive the merge")
	}
}

// A native credential the pool quarantined as dead yields the reading to a
// working LiteLLM-held copy of the same account.
func TestCrossSourceMergePrefersWorkingCredential(t *testing.T) {
	secret := "sk-ant-oatDEAD"
	out := Discover(Inputs{
		AuthStore: authStore(map[string]any{
			"anthropic": []any{poolEntry(map[string]any{
				"id":           "claude-dead",
				"access_token": secret,
				"last_status":  "dead",
			})},
		}, nil),
		Env: map[string]string{},
		LiteLLM: LiteLLMInputs{
			Configured: true,
			Status:     liteLLMStatusOK,
			ModelInfo: []any{
				litellmRow("hermes", map[string]any{
					"model":   "anthropic/claude-opus-4-5",
					"api_key": secret,
				}),
			},
		},
	})
	if len(out.Accounts) != 1 {
		t.Fatalf("got %+v", out.Accounts)
	}
	if out.Accounts[0].Credential.Kind != CredKindLiteLLM {
		t.Fatalf("dead native credential must not supply the reading: %+v", out.Accounts[0].Credential)
	}
}

// Two anthropic credentials whose OAuth profiles share an account UUID, with
// no organization known, are the same Claude account wherever the secret is
// held.
func TestAnthropicIdentityMerge(t *testing.T) {
	nativeSecret := "sk-ant-oat111"
	litellmSecret := "sk-ant-oat222"
	uuid := "acct-uuid-1"
	out := Discover(Inputs{
		Env: map[string]string{"ANTHROPIC_API_KEY": nativeSecret},
		LiteLLM: LiteLLMInputs{
			Configured: true,
			Status:     liteLLMStatusOK,
			ModelInfo: []any{
				litellmRow("hermes", map[string]any{
					"model":   "anthropic/claude-opus-4-5",
					"api_key": litellmSecret,
				}),
			},
		},
		Identities: []Identity{
			{Fingerprint: SecretFingerprint(nativeSecret), AccountUUID: uuid},
			{Fingerprint: SecretFingerprint(litellmSecret), AccountUUID: uuid},
		},
	})
	anthropic := accountsForProvider(out, "anthropic")
	if len(anthropic) != 1 {
		t.Fatalf("same account UUID must merge, got %+v", anthropic)
	}
	merged := anthropic[0]
	if len(merged.Fingerprints) != 2 {
		t.Fatalf("both fingerprints must stay attached: %+v", merged.Fingerprints)
	}
	if merged.Credential.Kind != CredKindEnv {
		t.Fatalf("native credential should win the row, got %+v", merged.Credential)
	}
}

// claudeLogin is one Claude OAuth login of the fixture account uuid-person.
// An empty org is a profile that named no organization.
type claudeLogin struct {
	id      string
	org     string
	litellm bool
	dead    bool
}

const claudeAPIBase = "https://api.anthropic.com"

func (l claudeLogin) secret() string { return "sk-ant-oat-" + l.id }

func (l claudeLogin) fingerprint() string { return SecretFingerprint(l.secret()) }

// key is the row key the login has when nothing else shares its row.
func (l claudeLogin) key() string {
	if l.litellm {
		return "anthropic:" + keyHash("llsecret:"+l.fingerprint()+"|"+hostFamily(claudeAPIBase))
	}
	return "anthropic:" + keyHash("pool:anthropic:"+l.id)
}

func claudeInputs(logins ...claudeLogin) Inputs {
	var pool, routes []any
	in := Inputs{Env: map[string]string{}}
	for _, l := range logins {
		if l.litellm {
			routes = append(routes, litellmRow(l.id, map[string]any{
				"model":    "anthropic/claude-opus-4-5",
				"api_base": claudeAPIBase,
				"api_key":  l.secret(),
			}))
		} else {
			entry := map[string]any{"id": l.id, "access_token": l.secret()}
			if l.dead {
				entry["last_status"] = deadPoolStatus
			}
			pool = append(pool, poolEntry(entry))
		}
		in.Identities = append(in.Identities, Identity{
			Fingerprint:      l.fingerprint(),
			AccountUUID:      "uuid-person",
			OrganizationUUID: l.org,
		})
	}
	in.AuthStore = authStore(map[string]any{"anthropic": pool}, nil)
	in.LiteLLM = LiteLLMInputs{Configured: true, Status: liteLLMStatusOK, ModelInfo: routes}
	return in
}

// withRows seeds the state an earlier tick persisted: each owner has a row,
// numbered in the given order and bound to its own channel.
func withRows(in Inputs, owners ...claudeLogin) Inputs {
	in.PriorOrdinals = map[string]int{}
	in.PriorChannels = map[string]string{}
	for i, owner := range owners {
		in.PriorOrdinals[owner.key()] = i + 1
		in.PriorChannels[owner.key()] = "c-" + owner.id
	}
	in.PriorHighWater = map[string]int{"anthropic": len(owners)}
	return in
}

// rowHolding returns the one row that carries the login's fingerprint.
func rowHolding(t *testing.T, out Outputs, l claudeLogin) Account {
	t.Helper()
	var found []Account
	for _, acct := range accountsForProvider(out, "anthropic") {
		for _, fp := range acct.Fingerprints {
			if fp == l.fingerprint() {
				found = append(found, acct)
			}
		}
	}
	if len(found) != 1 {
		t.Fatalf("login %s must be in exactly one row, got %d: %+v", l.id, len(found), out.Accounts)
	}
	return found[0]
}

// readsWith reports whether the row's quota is read with the login's secret.
func readsWith(row Account, l claudeLogin) bool {
	return row.Credential.Fingerprint == l.fingerprint()
}

func loginOrders(logins []claudeLogin) [][]claudeLogin {
	if len(logins) < 2 {
		return [][]claudeLogin{logins}
	}
	var orders [][]claudeLogin
	for i := range logins {
		rest := append(append([]claudeLogin{}, logins[:i]...), logins[i+1:]...)
		for _, tail := range loginOrders(rest) {
			orders = append(orders, append([]claudeLogin{logins[i]}, tail...))
		}
	}
	return orders
}

// A Team seat and a personal plan under one email share the account UUID but
// not the organization: two plans, two quotas, two rows. The row that was
// there first keeps its key, number and channel; the other gets new ones.
func TestAnthropicOrganizationsStaySeparate(t *testing.T) {
	team := claudeLogin{id: "team", org: "org-team"}
	personal := claudeLogin{id: "personal", org: "org-personal"}
	viaLiteLLM := func(l claudeLogin) claudeLogin { l.litellm = true; return l }
	for name, pair := range map[string][2]claudeLogin{
		"personal joins team":                 {team, personal},
		"team joins personal":                 {personal, team},
		"litellm personal joins native team":  {team, viaLiteLLM(personal)},
		"native team joins litellm personal":  {viaLiteLLM(personal), team},
		"litellm personal joins litellm team": {viaLiteLLM(team), viaLiteLLM(personal)},
		"litellm team joins litellm personal": {viaLiteLLM(personal), viaLiteLLM(team)},
	} {
		t.Run(name, func(t *testing.T) {
			existing, added := pair[0], pair[1]
			for _, order := range loginOrders([]claudeLogin{existing, added}) {
				out := Discover(withRows(claudeInputs(order...), existing))
				if n := len(accountsForProvider(out, "anthropic")); n != 2 {
					t.Fatalf("two organizations must be two rows, got %d: %+v", n, out.Accounts)
				}
				for _, l := range []claudeLogin{existing, added} {
					row := rowHolding(t, out, l)
					if row.Key != l.key() || !readsWith(row, l) || len(row.Fingerprints) != 1 {
						t.Fatalf("login %s must keep its own key, credential and fingerprint, got %+v", l.id, row)
					}
				}
				if n, channel := out.Ordinals[existing.key()], out.Channels[existing.key()]; n != 1 || channel != "c-"+existing.id {
					t.Fatalf("existing row must keep ordinal 1 and its channel, got %d / %q", n, channel)
				}
				if n := out.Ordinals[added.key()]; n != 2 {
					t.Fatalf("added login must take the next ordinal, got %d", n)
				}
				if channel, bound := out.Channels[added.key()]; bound {
					t.Fatalf("added login must get a new channel, got bound to %q", channel)
				}
			}
		})
	}
}

// Inside one organization nothing changes: the native login and the
// LiteLLM-held one are one row, and a dead native credential yields the
// reading to the live copy of its own plan, never of the other plan.
func TestAnthropicSameOrganizationMerges(t *testing.T) {
	team := claudeLogin{id: "team", org: "org-team"}
	teamRoute := claudeLogin{id: "team-route", org: "org-team", litellm: true}
	personal := claudeLogin{id: "personal", org: "org-personal", dead: true}
	personalRoute := claudeLogin{id: "personal-route", org: "org-personal", litellm: true}

	out := Discover(claudeInputs(team, teamRoute))
	if n := len(accountsForProvider(out, "anthropic")); n != 1 {
		t.Fatalf("one organization must be one row, got %d: %+v", n, out.Accounts)
	}

	out = Discover(claudeInputs(personal, team, personalRoute, teamRoute))
	if n := len(accountsForProvider(out, "anthropic")); n != 2 {
		t.Fatalf("two organizations must be two rows, got %d: %+v", n, out.Accounts)
	}
	for _, plan := range []struct{ native, route, reads claudeLogin }{
		{native: team, route: teamRoute, reads: team},
		{native: personal, route: personalRoute, reads: personalRoute},
	} {
		row := rowHolding(t, out, plan.native)
		if row.Key != plan.native.key() || row.Source != SourceBoth {
			t.Fatalf("native login must own the merged row, got %+v", row)
		}
		if twin := rowHolding(t, out, plan.route); twin.Key != row.Key {
			t.Fatalf("litellm login must share the native row, got %q and %q", twin.Key, row.Key)
		}
		if !readsWith(row, plan.reads) {
			t.Fatalf("row of %s must read with %s, got %+v", plan.native.id, plan.reads.id, row.Credential)
		}
	}
}

// A login without an organization still merges on the account UUID.
func TestAnthropicMissingOrganizationKeepsMerging(t *testing.T) {
	for name, logins := range map[string][]claudeLogin{
		"no organization known": {{id: "first"}, {id: "second"}, {id: "route", litellm: true}},
		"one organization known": {
			{id: "first"}, {id: "team", org: "org-team"}, {id: "route", litellm: true},
		},
		"only litellm knows the organization": {{id: "first"}, {id: "route", org: "org-team", litellm: true}},
	} {
		t.Run(name, func(t *testing.T) {
			for _, order := range loginOrders(logins) {
				out := Discover(claudeInputs(order...))
				if n := len(accountsForProvider(out, "anthropic")); n != 1 {
					t.Fatalf("%+v: must stay one row, got %d: %+v", order, n, out.Accounts)
				}
				for _, l := range logins {
					rowHolding(t, out, l)
				}
			}
		})
	}
}

// Once a second organization appears, a login without an organization leaves
// the row it shared. The key, ordinal and channel stay with the login that
// owns the key; every other login gets a new row, never that one.
func TestAnthropicSecondOrganizationMovesNoKey(t *testing.T) {
	unknown := claudeLogin{id: "unknown"}
	team := claudeLogin{id: "team", org: "org-team"}
	personal := claudeLogin{id: "personal", org: "org-personal"}
	for _, before := range loginOrders([]claudeLogin{unknown, team}) {
		owner := before[0]
		first := Discover(claudeInputs(before...))
		if rows := accountsForProvider(first, "anthropic"); len(rows) != 1 || rows[0].Key != owner.key() {
			t.Fatalf("%+v: setup must be one row under the first login's key, got %+v", before, rows)
		}
		for _, after := range loginOrders([]claudeLogin{unknown, team, personal}) {
			in := claudeInputs(after...)
			in.PriorOrdinals, in.PriorHighWater = first.Ordinals, first.HighWater
			in.PriorChannels = map[string]string{owner.key(): "c-shared"}
			out := Discover(in)
			if n := len(accountsForProvider(out, "anthropic")); n != 3 {
				t.Fatalf("%+v then %+v: must be three rows, got %d: %+v", before, after, n, out.Accounts)
			}
			for _, l := range after {
				row := rowHolding(t, out, l)
				if row.Key != l.key() || !readsWith(row, l) {
					t.Fatalf("%+v then %+v: login %s must keep its own key and credential, got %+v", before, after, l.id, row)
				}
				if kept := row.Ordinal == 1 && out.Channels[row.Key] == "c-shared"; kept != (l == owner) {
					t.Fatalf("%+v then %+v: ordinal 1 and its channel belong to %s, login %s got %d / %q",
						before, after, owner.id, l.id, row.Ordinal, out.Channels[row.Key])
				}
			}
		}
	}
}

// Two logins share a row exactly when both name the same organization. The
// input order and the surface holding each login change nothing.
func TestAnthropicGroupingIgnoresInputOrder(t *testing.T) {
	for surfaces := range 1 << 4 {
		logins := []claudeLogin{
			{id: "unknown"},
			{id: "team-a", org: "org-team"},
			{id: "team-b", org: "org-team"},
			{id: "personal", org: "org-personal"},
		}
		for i := range logins {
			logins[i].litellm = surfaces&(1<<i) != 0
		}
		for _, order := range loginOrders(logins) {
			out := Discover(claudeInputs(order...))
			for _, a := range logins {
				for _, b := range logins {
					together := rowHolding(t, out, a).Key == rowHolding(t, out, b).Key
					if want := a == b || (a.org != "" && a.org == b.org); together != want {
						t.Fatalf("%+v: %s and %s share a row = %v, want %v", order, a.id, b.id, together, want)
					}
				}
			}
		}
	}
}

// A rejected login whose plan is unknown retires its own row only: both
// plans stay rendered.
func TestAnthropicUnknownPlanAuthDeadHidesNoPlan(t *testing.T) {
	unknown := claudeLogin{id: "unknown"}
	team := claudeLogin{id: "team", org: "org-team"}
	personal := claudeLogin{id: "personal", org: "org-personal", litellm: true}
	for _, order := range loginOrders([]claudeLogin{unknown, team, personal}) {
		in := withRows(claudeInputs(order...), unknown, personal)
		in.AccountStatus = map[string]string{
			unknown.key():  accountStatusAuthDead,
			personal.key(): accountStatusOK,
		}
		out := Discover(in)
		for _, l := range order {
			if row := rowHolding(t, out, l); row.Superseded != (l == unknown) {
				t.Fatalf("%+v: only the rejected login may be superseded, row of %s: %+v", order, l.id, row)
			}
		}
	}
}

// --- probes -------------------------------------------------------------------

// Every Anthropic fingerprint without a fetched identity is requested for
// probing, from both surfaces; known identities are not re-requested.
func TestAnthropicProbeRequests(t *testing.T) {
	nativeSecret := "sk-ant-oatAAA"
	litellmSecret := "sk-ant-oatBBB"
	in := Inputs{
		Env: map[string]string{"ANTHROPIC_API_KEY": nativeSecret},
		LiteLLM: LiteLLMInputs{
			Configured: true,
			Status:     liteLLMStatusOK,
			ModelInfo: []any{
				litellmRow("hermes", map[string]any{
					"model":   "anthropic/claude-opus-4-5",
					"api_key": litellmSecret,
				}),
			},
		},
	}
	out := Discover(in)
	want := map[string]bool{
		SecretFingerprint(nativeSecret):  false,
		SecretFingerprint(litellmSecret): false,
	}
	for _, req := range out.ProbeRequests {
		if req.Provider != "anthropic" {
			t.Fatalf("probe for wrong provider: %+v", req)
		}
		if _, ok := want[req.Fingerprint]; !ok {
			t.Fatalf("unexpected probe fingerprint %q", req.Fingerprint)
		}
		if req.Credential.Kind == "" {
			t.Fatalf("probe must carry the credential reference: %+v", req)
		}
		want[req.Fingerprint] = true
	}
	for fp, seen := range want {
		if !seen {
			t.Fatalf("fingerprint %q never requested", fp)
		}
	}

	in.Identities = []Identity{{Fingerprint: SecretFingerprint(nativeSecret), AccountUUID: "u1"}}
	out = Discover(in)
	for _, req := range out.ProbeRequests {
		if req.Fingerprint == SecretFingerprint(nativeSecret) {
			t.Fatal("known identity re-requested")
		}
	}
}

// --- ordinals -----------------------------------------------------------------

// Ordinals bind to account keys, survive tick boundaries, and retired
// numbers are never reused.
func TestOrdinalsStableAcrossTicks(t *testing.T) {
	zaiEntry := func(id, token string) map[string]any {
		return poolEntry(map[string]any{"id": id, "access_token": token})
	}
	first := Discover(Inputs{
		AuthStore: authStore(map[string]any{
			"zai": []any{zaiEntry("z-1", "tok-one"), zaiEntry("z-2", "tok-two")},
		}, nil),
		Env: map[string]string{},
	})
	zai := accountsForProvider(first, "zai")
	if len(zai) != 2 {
		t.Fatalf("setup: got %+v", first.Accounts)
	}
	seen := map[int]bool{}
	for _, acct := range zai {
		if acct.Ordinal <= 0 {
			t.Fatalf("ordinal unassigned for %q", acct.Key)
		}
		if seen[acct.Ordinal] {
			t.Fatalf("duplicate ordinal %d", acct.Ordinal)
		}
		seen[acct.Ordinal] = true
	}

	// Tick 2: first account retired, a third appears. Survivors keep their
	// numbers; the newcomer takes the high water, not the retired number.
	retiredKey := zai[0].Key
	survivor := zai[1]
	second := Discover(Inputs{
		AuthStore: authStore(map[string]any{
			"zai": []any{zaiEntry("z-2", "tok-two"), zaiEntry("z-3", "tok-three")},
		}, nil),
		Env:            map[string]string{},
		PriorOrdinals:  first.Ordinals,
		PriorHighWater: first.HighWater,
	})
	zai2 := accountsForProvider(second, "zai")
	if len(zai2) != 2 {
		t.Fatalf("tick 2: got %+v", second.Accounts)
	}
	var newcomer *Account
	for i := range zai2 {
		if zai2[i].Key == survivor.Key {
			if zai2[i].Ordinal != survivor.Ordinal {
				t.Fatalf("survivor ordinal changed: %d → %d", survivor.Ordinal, zai2[i].Ordinal)
			}
		} else {
			newcomer = &zai2[i]
		}
	}
	if newcomer == nil {
		t.Fatal("newcomer missing")
	}
	if _, reused := seen[newcomer.Ordinal]; reused && newcomer.Ordinal == first.Ordinals[retiredKey] {
		t.Fatalf("retired ordinal %d reused", newcomer.Ordinal)
	}
	if newcomer.Ordinal <= survivor.Ordinal && newcomer.Ordinal == first.Ordinals[retiredKey] {
		t.Fatalf("newcomer took retired ordinal %d", newcomer.Ordinal)
	}
}

// Legacy z.ai wallet state keyed by pool entry id seeds ordinals.
func TestLegacyEntryOrdinalsSeeded(t *testing.T) {
	out := Discover(Inputs{
		AuthStore: authStore(map[string]any{
			"zai": []any{poolEntry(map[string]any{"id": "zai-wallet-0", "access_token": "tok-a"})},
		}, nil),
		Env:                  map[string]string{},
		PriorOrdinalsByEntry: map[string]int{"zai-wallet-0": 7},
	})
	acct := accountsForProvider(out, "zai")[0]
	if acct.Ordinal != 7 {
		t.Fatalf("ordinal = %d, want seeded 7", acct.Ordinal)
	}
	if out.HighWater["zai"] < 7 {
		t.Fatalf("high water must cover seeded ordinals: %+v", out.HighWater)
	}
}

// --- warnings ------------------------------------------------------------------

// Malformed pool rows warn but never abort discovery.
func TestWarningsDoNotAbort(t *testing.T) {
	out := Discover(Inputs{
		AuthStore: authStore(map[string]any{
			"kimi": []any{
				"not-an-object",
				poolEntry(map[string]any{"access_token": "sk-kimi-no-id"}),
				poolEntry(map[string]any{"id": "ok", "access_token": "sk-kimi-good"}),
			},
		}, nil),
		Env: map[string]string{},
	})
	if len(accountsForProvider(out, "kimi")) != 1 {
		t.Fatalf("valid row must survive malformed siblings, got %+v", out.Accounts)
	}
	if len(out.Warnings) < 2 {
		t.Fatalf("expected warnings for the malformed rows, got %v", out.Warnings)
	}
}

// --- registry --------------------------------------------------------------------

func TestRegistryMappings(t *testing.T) {
	cases := []struct {
		name string
		got  string
		want string
	}{
		{"slug kimi-coding", providerBySlug("kimi-coding").ID, "kimi"},
		{"slug openai-codex", providerBySlug("openai-codex").ID, "codex"},
		{"host moonshot", providerByHost("api.moonshot.cn").ID, "kimi"},
		{"host dashscope", providerByHost("dashscope.aliyuncs.com").ID, "alibaba"},
		{"token sk-ant", providerByToken("sk-ant-oatXYZ").ID, "anthropic"},
		{"token sk-or", providerByToken("sk-or-v1-abc").ID, "openrouter"},
		{"family glm", providerByModelFamily("glm").ID, "zai"},
		{"family qwen", providerByModelFamily("qwen").ID, "alibaba"},
		{"env MINIMAX", providerByEnvVar("MINIMAX_API_KEY").ID, "minimax"},
	}
	for _, tc := range cases {
		if tc.got != tc.want {
			t.Errorf("%s: got %q, want %q", tc.name, tc.got, tc.want)
		}
	}
	if spec := providerByToken("sk-generic-virtual-key"); spec != nil {
		t.Errorf("bare sk- must never resolve (LiteLLM virtual keys), got %q", spec.ID)
	}
	if spec := providerByEnvVar("GITHUB_TOKEN"); spec != nil {
		t.Errorf("GITHUB_TOKEN is not a Copilot credential, got %q", spec.ID)
	}
}

func TestHostFamily(t *testing.T) {
	cases := []struct{ in, want string }{
		{"https://api.kimi.com/coding/v1", "kimi.com"},
		{"https://api.moonshot.cn/v1", "kimi.com"},
		{"https://api.anthropic.com", "anthropic.com"},
		{"http://10.0.0.5:9000/v1", "10.0.0.5:9000"},
		{"https://proxy.example.com:8443/v1", "example.com"},
		{"", ""},
	}
	for _, tc := range cases {
		if got := hostFamily(tc.in); got != tc.want {
			t.Errorf("hostFamily(%q) = %q, want %q", tc.in, got, tc.want)
		}
	}
	// Registry hosts collapse: the same Kimi key reachable via either
	// moonshot host is one account family.
	if hostFamily("https://api.kimi.com") != hostFamily("https://api.moonshot.cn") {
		t.Error("kimi hosts must share a family")
	}
	// Distinct unknown proxies never merge.
	if hostFamily("http://10.0.0.5:9000") == hostFamily("http://10.0.0.6:9000") {
		t.Error("distinct proxy IPs must keep distinct families")
	}
}

// The env allowlist the adapter filters bridge inputs by: sorted, unique,
// and every entry resolves back to a registry provider — a drifted list
// silently stops filtering or drops discovery of a whole provider.
func TestRegistryEnvVars(t *testing.T) {
	vars := RegistryEnvVars()
	if len(vars) == 0 {
		t.Fatal("registry must expose env vars for bare .env discovery")
	}
	seen := map[string]bool{}
	for i, name := range vars {
		if name == "" {
			t.Fatalf("empty env var at index %d", i)
		}
		if seen[name] {
			t.Fatalf("duplicate env var %q", name)
		}
		seen[name] = true
		if i > 0 && vars[i-1] >= name {
			t.Fatalf("env vars not sorted: %q before %q", vars[i-1], name)
		}
		if providerByEnvVar(name) == nil {
			t.Fatalf("allowlisted env var %q resolves to no provider", name)
		}
	}
}

// --- display order ----------------------------------------------------------

// The bridge's DisplayOrder settles equal quota ranks on the wall: providers
// in sorted order, one provider's rows in label-number order, hidden and
// superseded rows absent.
func TestDisplayOrderGroupsRenderedRowsInLabelNumberOrder(t *testing.T) {
	nativeKimiKey := "kimi:" + keyHash("pool:kimi:k-dead")
	routeKey := routeAccountKey("kimi", hostFamily("https://api.kimi.com/coding/v1"), "kimi-deploy-1")
	out := Discover(Inputs{
		AuthStore: authStore(map[string]any{
			"anthropic": []any{
				poolEntry(map[string]any{"id": "c1", "access_token": "sk-ant-one"}),
				poolEntry(map[string]any{"id": "c2", "access_token": "sk-ant-two"}),
				poolEntry(map[string]any{"id": "c3", "access_token": "sk-ant-three"}),
			},
			"kimi": []any{poolEntry(map[string]any{"id": "k-dead", "access_token": "sk-kimi-DEAD"})},
			"zai":  []any{poolEntry(map[string]any{"id": "z1", "access_token": "zai-tok"})},
			"openai-codex": []any{
				poolEntry(map[string]any{"id": "cx1", "access_token": "codex-tok"}),
			},
		}, nil),
		Env:              map[string]string{},
		EnabledProviders: map[string]any{"zai": false},
		AccountStatus: map[string]string{
			nativeKimiKey: accountStatusAuthDead,
			routeKey:      accountStatusOK,
		},
		LiteLLM: LiteLLMInputs{
			Configured: true,
			Status:     liteLLMStatusOK,
			ModelInfo: map[string]any{"data": []any{
				map[string]any{
					"model_name": "hermes-kimi",
					"model_info": map[string]any{"id": "kimi-deploy-1"},
					"litellm_params": map[string]any{
						"model":    "kimi/kimi-for-coding",
						"api_base": "https://api.kimi.com/coding/v1",
					},
				},
			}},
		},
	})

	// Exactly the rendered rows take a slot: the hidden z.ai account and
	// the superseded native Kimi account never appear.
	rendered := map[string]Account{}
	for _, acct := range out.Accounts {
		if !acct.Hidden && !acct.Superseded {
			rendered[acct.Key] = acct
		}
	}
	if len(out.DisplayOrder) != len(rendered) {
		t.Fatalf("display order must cover exactly the rendered rows, got %v", out.DisplayOrder)
	}
	seen := map[string]bool{}
	for _, key := range out.DisplayOrder {
		if _, ok := rendered[key]; !ok {
			t.Fatalf("display order carries a non-rendered row %q", key)
		}
		if seen[key] {
			t.Fatalf("display order repeats %q", key)
		}
		seen[key] = true
	}

	// Provider groups are contiguous and provider-sorted.
	var groups []string
	for _, key := range out.DisplayOrder {
		provider := rendered[key].Provider
		if len(groups) == 0 || groups[len(groups)-1] != provider {
			groups = append(groups, provider)
		}
	}
	wantGroups := []string{"anthropic", "codex", "kimi"}
	if strings.Join(groups, ",") != strings.Join(wantGroups, ",") {
		t.Fatalf("groups must be contiguous and provider-sorted, got %v (order %v)", groups, out.DisplayOrder)
	}

	// Within the Claude group the keys walk the labels 1, 2, 3 — the
	// label-number order the adapter must never re-sort.
	var claudeLabels []string
	for _, key := range out.DisplayOrder {
		if rendered[key].Provider == "anthropic" {
			claudeLabels = append(claudeLabels, rendered[key].Label)
		}
	}
	wantLabels := []string{"Claude 1", "Claude 2", "Claude 3"}
	if strings.Join(claudeLabels, ",") != strings.Join(wantLabels, ",") {
		t.Fatalf("claude group must walk the labels in order, got %v", claudeLabels)
	}
}

// Display order follows the persisted ordinal bindings, not the account
// key: when the third-linked Claude holds ordinal 1, its row leads the
// group and wears "Claude 1".
func TestDisplayOrderFollowsOrdinalsNotKeys(t *testing.T) {
	seeded := "anthropic:" + keyHash("pool:anthropic:c3")
	out := Discover(Inputs{
		AuthStore: authStore(map[string]any{
			"anthropic": []any{
				poolEntry(map[string]any{"id": "c1", "access_token": "sk-ant-one"}),
				poolEntry(map[string]any{"id": "c2", "access_token": "sk-ant-two"}),
				poolEntry(map[string]any{"id": "c3", "access_token": "sk-ant-three"}),
			},
		}, nil),
		Env:            map[string]string{},
		PriorOrdinals:  map[string]int{seeded: 1},
		PriorHighWater: map[string]int{"anthropic": 1},
	})

	if len(out.DisplayOrder) != 3 || out.DisplayOrder[0] != seeded {
		t.Fatalf("the ordinal-1 row must lead the group, got %v", out.DisplayOrder)
	}
	leader := accountByKey(out, seeded)
	if leader == nil || leader.Label != "Claude 1" {
		t.Fatalf("the ordinal-1 row must wear Claude 1, got %+v", leader)
	}
	for n, key := range out.DisplayOrder {
		acct := accountByKey(out, key)
		want := "Claude " + itoa(n+1)
		if acct == nil || acct.Label != want {
			t.Fatalf("position %d must wear %q, got %+v", n, want, acct)
		}
	}
}

// Nothing rendered (no accounts, or every account hidden) means an empty
// display order — never a nil-vs-empty surprise for the adapter.
func TestDisplayOrderEmptyWhenNothingRenders(t *testing.T) {
	out := Discover(Inputs{Env: map[string]string{}})
	if len(out.DisplayOrder) != 0 {
		t.Fatalf("no accounts must mean no display order, got %v", out.DisplayOrder)
	}

	hidden := Discover(Inputs{
		AuthStore: authStore(map[string]any{
			"kimi": []any{poolEntry(map[string]any{"id": "k1", "access_token": "sk-kimi-x"})},
		}, nil),
		Env:              map[string]string{},
		EnabledProviders: map[string]any{"kimi": false},
	})
	if len(hidden.Accounts) != 1 || !hidden.Accounts[0].Hidden {
		t.Fatalf("the hide-list must flag the account, got %+v", hidden.Accounts)
	}
	if len(hidden.DisplayOrder) != 0 {
		t.Fatalf("a hidden row takes no display slot, got %v", hidden.DisplayOrder)
	}
}

// A retired ordinal leaves a gap; the display order follows the surviving
// ordinals while the labels renumber gap-free over the rendered rows.
func TestDisplayOrderKeepsOrdinalGaps(t *testing.T) {
	c1 := "anthropic:" + keyHash("pool:anthropic:c1")
	c2 := "anthropic:" + keyHash("pool:anthropic:c2")
	c3 := "anthropic:" + keyHash("pool:anthropic:c3")
	out := Discover(Inputs{
		AuthStore: authStore(map[string]any{
			"anthropic": []any{
				poolEntry(map[string]any{"id": "c1", "access_token": "sk-ant-one"}),
				poolEntry(map[string]any{"id": "c2", "access_token": "sk-ant-two"}),
				poolEntry(map[string]any{"id": "c3", "access_token": "sk-ant-three"}),
			},
		}, nil),
		Env:            map[string]string{},
		PriorOrdinals:  map[string]int{c1: 1, c3: 3}, // ordinal 2 retired
		PriorHighWater: map[string]int{"anthropic": 3},
	})

	// The new account takes the next high-water number (4), never the
	// retired 2, so the wall walks ordinals 1, 3, 4.
	want := []string{c1, c3, c2}
	if strings.Join(out.DisplayOrder, ",") != strings.Join(want, ",") {
		t.Fatalf("display order must follow the surviving ordinals, got %v want %v", out.DisplayOrder, want)
	}
	for n, key := range out.DisplayOrder {
		acct := accountByKey(out, key)
		wantLabel := "Claude " + itoa(n+1)
		if acct == nil || acct.Label != wantLabel {
			t.Fatalf("position %d must wear %q, got %+v", n, wantLabel, acct)
		}
	}
}

// Two accounts holding the same ordinal (a corrupted prior binding) order
// by account key — deterministic, never a coin flip between ticks.
func TestDisplayOrderTiesBreakByKey(t *testing.T) {
	c1 := "anthropic:" + keyHash("pool:anthropic:c1")
	c2 := "anthropic:" + keyHash("pool:anthropic:c2")
	c3 := "anthropic:" + keyHash("pool:anthropic:c3")
	out := Discover(Inputs{
		AuthStore: authStore(map[string]any{
			"anthropic": []any{
				poolEntry(map[string]any{"id": "c1", "access_token": "sk-ant-one"}),
				poolEntry(map[string]any{"id": "c2", "access_token": "sk-ant-two"}),
				poolEntry(map[string]any{"id": "c3", "access_token": "sk-ant-three"}),
			},
		}, nil),
		Env:            map[string]string{},
		PriorOrdinals:  map[string]int{c1: 1, c2: 1},
		PriorHighWater: map[string]int{"anthropic": 1},
	})

	first, second := c1, c2
	if second < first {
		first, second = second, first
	}
	want := []string{first, second, c3}
	if strings.Join(out.DisplayOrder, ",") != strings.Join(want, ",") {
		t.Fatalf("ordinal ties must break by account key, got %v want %v", out.DisplayOrder, want)
	}
}
