package modelaccounts

import (
	"encoding/base64"
	"encoding/json"
	"strings"
	"testing"
)

// jwtToken builds an unsigned JWT-shaped token carrying the given claims.
// The bridge never verifies signatures; identity derivation only reads the
// payload. Claims are synthetic fixture values — never real account data.
func jwtToken(t *testing.T, claims map[string]any) string {
	t.Helper()
	payload, err := json.Marshal(claims)
	if err != nil {
		t.Fatalf("marshal claims: %v", err)
	}
	header := base64.RawURLEncoding.EncodeToString([]byte(`{"alg":"none","typ":"JWT"}`))
	return header + "." + base64.RawURLEncoding.EncodeToString(payload) + ".fixture-sig"
}

// codexHome mirrors the live finding: auth.json providers.openai-codex.tokens
// (the store slot) and credential_pool.openai-codex entry carry the SAME
// access token. Discovery must emit ONE Codex account.
func codexHome(t *testing.T, poolToken, storeToken string) map[string]any {
	t.Helper()
	return authStore(
		map[string]any{
			"openai-codex": []any{poolEntry(map[string]any{
				"id":           "codex-pool-1",
				"access_token": poolToken,
				"auth_type":    "oauth",
			})},
		},
		map[string]any{
			"openai-codex": map[string]any{
				"tokens":   map[string]any{"access_token": storeToken},
				"base_url": "https://chatgpt.com/backend-api/codex",
			},
		},
	)
}

// --- same-secret twins (store slot vs pool entry) ---------------------------

// Live finding: the Codex store slot and the pool entry hold the SAME access
// token, yet discovery rendered "Codex 1" and "Codex 2". Same secret across
// the two native stores is one account.
func TestStoreSlotPoolEntrySameTokenCollapses(t *testing.T) {
	token := jwtToken(t, map[string]any{"chatgpt_account_id": "codex-acct-fixture-A"})
	out := Discover(Inputs{AuthStore: codexHome(t, token, token), Env: map[string]string{}})

	codex := accountsForProvider(out, "codex")
	if len(codex) != 1 {
		t.Fatalf("same token in store slot and pool entry must collapse to one account, got %d", len(codex))
	}
	acct := codex[0]
	if acct.Credential.Kind != CredKindInline || acct.Credential.EntryID != "codex-pool-1" {
		t.Fatalf("surviving credential = %+v, want the inline pool entry (stable binding id)", acct.Credential)
	}
	if acct.Label != acct.BaseLabel {
		t.Fatalf("single account must be unnumbered, got label %q", acct.Label)
	}
}

// A store slot whose token matches NOTHING in the pool stays its own account
// (rotation regression guard for the store-slot identity rule).
func TestStoreSlotAloneStaysOwnAccount(t *testing.T) {
	storeToken := jwtToken(t, map[string]any{"chatgpt_account_id": "codex-acct-fixture-B"})
	out := Discover(Inputs{
		AuthStore: authStore(nil, map[string]any{
			"openai-codex": map[string]any{
				"tokens":   map[string]any{"access_token": storeToken},
				"base_url": "https://chatgpt.com/backend-api/codex",
			},
		}),
		Env: map[string]string{},
	})
	codex := accountsForProvider(out, "codex")
	if len(codex) != 1 {
		t.Fatalf("lone store slot must be one account, got %d", len(codex))
	}
	if codex[0].Credential.Kind != CredKindStore {
		t.Fatalf("credential = %+v, want store slot", codex[0].Credential)
	}
}

// --- JWT account identity ----------------------------------------------------

// Live finding: the Grok store slot plus TWO pool entries are ONE upstream
// account — the store slot and one pool entry share a token, the other pool
// entry holds a different token with the SAME JWT account claim. Discovery
// must emit ONE Grok row.
func TestGrokStoreAndPoolEntriesOneAccountCollapse(t *testing.T) {
	tokenA := jwtToken(t, map[string]any{"account": "xai-acct-fixture-shared", "iat": 1})
	tokenB := jwtToken(t, map[string]any{"account": "xai-acct-fixture-shared", "iat": 2})
	if tokenA == tokenB {
		t.Fatal("fixture tokens must differ")
	}
	out := Discover(Inputs{
		AuthStore: authStore(
			map[string]any{
				"xai-oauth": []any{
					poolEntry(map[string]any{"id": "grok-pool-1", "access_token": tokenA}),
					poolEntry(map[string]any{"id": "grok-pool-2", "access_token": tokenB}),
				},
			},
			map[string]any{
				"xai-oauth": map[string]any{
					"tokens":   map[string]any{"access_token": tokenA},
					"base_url": "https://grok.com",
				},
			},
		),
		Env: map[string]string{},
	})

	grok := accountsForProvider(out, "grok")
	if len(grok) != 1 {
		t.Fatalf("store slot + two pool entries of one upstream account must collapse to one row, got %d", len(grok))
	}
	acct := grok[0]
	if acct.Credential.EntryID != "grok-pool-1" {
		t.Fatalf("surviving credential = %+v, want first-seen pool entry", acct.Credential)
	}
	if len(acct.Fingerprints) != 2 {
		t.Fatalf("both secret fingerprints stay attached, got %v", acct.Fingerprints)
	}
	if acct.Label != acct.BaseLabel {
		t.Fatalf("single account must be unnumbered, got label %q", acct.Label)
	}
}

// Rotated tokens of the same Codex account (store slot fresh, pool copy
// stale) share the chatgpt account id claim: still one row.
func TestCodexJWTIdentityMergesRotatedTokens(t *testing.T) {
	fresh := jwtToken(t, map[string]any{"chatgpt_account_id": "codex-acct-fixture-C", "iat": 10})
	stale := jwtToken(t, map[string]any{"chatgpt_account_id": "codex-acct-fixture-C", "iat": 1})
	out := Discover(Inputs{AuthStore: codexHome(t, stale, fresh), Env: map[string]string{}})

	codex := accountsForProvider(out, "codex")
	if len(codex) != 1 {
		t.Fatalf("same chatgpt account id across rotated tokens must be one account, got %d", len(codex))
	}
}

// Genuinely different accounts stay separate: two pool entries whose JWT
// account claims differ are two rows, numbered.
func TestDistinctJWTIdentitiesStaySeparate(t *testing.T) {
	tokenA := jwtToken(t, map[string]any{"account": "xai-acct-fixture-one"})
	tokenB := jwtToken(t, map[string]any{"account": "xai-acct-fixture-two"})
	out := Discover(Inputs{
		AuthStore: authStore(map[string]any{
			"xai-oauth": []any{
				poolEntry(map[string]any{"id": "grok-pool-1", "access_token": tokenA}),
				poolEntry(map[string]any{"id": "grok-pool-2", "access_token": tokenB}),
			},
		}, nil),
		Env: map[string]string{},
	})
	grok := accountsForProvider(out, "grok")
	if len(grok) != 2 {
		t.Fatalf("distinct account claims must stay two accounts, got %d", len(grok))
	}
	labels := map[string]bool{}
	for _, acct := range grok {
		if acct.Label == acct.BaseLabel {
			t.Fatalf("two accounts of one provider must be numbered, got %q", acct.Label)
		}
		labels[acct.Label] = true
	}
	if len(labels) != 2 {
		t.Fatalf("labels must be distinct, got %v", labels)
	}
}

// The xAI "sub" claim is the fallback identity when "account" is absent.
func TestGrokSubClaimFallbackIdentity(t *testing.T) {
	tokenA := jwtToken(t, map[string]any{"sub": "xai-sub-fixture-shared", "iat": 1})
	tokenB := jwtToken(t, map[string]any{"sub": "xai-sub-fixture-shared", "iat": 2})
	out := Discover(Inputs{
		AuthStore: authStore(map[string]any{
			"xai-oauth": []any{
				poolEntry(map[string]any{"id": "grok-pool-1", "access_token": tokenA}),
				poolEntry(map[string]any{"id": "grok-pool-2", "access_token": tokenB}),
			},
		}, nil),
		Env: map[string]string{},
	})
	grok := accountsForProvider(out, "grok")
	if len(grok) != 1 {
		t.Fatalf("same sub claim must merge to one account, got %d", len(grok))
	}
}

// Non-JWT tokens carry no derivable identity: two different secrets stay two
// accounts (the probe/status path decides which one supplies the reading).
func TestNonJWTTokensNeverMerge(t *testing.T) {
	out := Discover(Inputs{
		AuthStore: authStore(map[string]any{
			"xai-oauth": []any{
				poolEntry(map[string]any{"id": "grok-pool-1", "access_token": "grok-plain-token-1"}),
				poolEntry(map[string]any{"id": "grok-pool-2", "access_token": "grok-plain-token-2"}),
			},
		}, nil),
		Env: map[string]string{},
	})
	grok := accountsForProvider(out, "grok")
	if len(grok) != 2 {
		t.Fatalf("non-JWT tokens have no identity to merge on, got %d accounts", len(grok))
	}
}

// Malformed JWT-shaped secrets must not crash discovery or invent identity.
func TestMalformedJWTTolerated(t *testing.T) {
	for _, token := range []string{"not-a-jwt", "a.b", "a.!!!.c", ".."} {
		out := Discover(Inputs{
			AuthStore: authStore(map[string]any{
				"openai-codex": []any{poolEntry(map[string]any{"id": "codex-pool-1", "access_token": token})},
			}, nil),
			Env: map[string]string{},
		})
		codex := accountsForProvider(out, "codex")
		if len(codex) != 1 {
			t.Fatalf("malformed token must still yield its account, got %d", len(codex))
		}
	}
}

// The surviving row prefers a usable credential: a dead pool entry merged
// with a live twin of the same account must not supply the reading.
func TestIdentityMergePrefersUsableCredential(t *testing.T) {
	tokenA := jwtToken(t, map[string]any{"account": "xai-acct-fixture-dead", "iat": 1})
	tokenB := jwtToken(t, map[string]any{"account": "xai-acct-fixture-dead", "iat": 2})
	out := Discover(Inputs{
		AuthStore: authStore(map[string]any{
			"xai-oauth": []any{
				poolEntry(map[string]any{"id": "grok-dead", "access_token": tokenA, "last_status": "dead"}),
				poolEntry(map[string]any{"id": "grok-live", "access_token": tokenB, "last_status": "ok"}),
			},
		}, nil),
		Env: map[string]string{},
	})
	grok := accountsForProvider(out, "grok")
	if len(grok) != 1 {
		t.Fatalf("same account must merge, got %d", len(grok))
	}
	if grok[0].Credential.EntryID != "grok-live" {
		t.Fatalf("dead credential must not supply the reading, got %+v", grok[0].Credential)
	}
}

// A JWT identity alone decides its login's row. The login's profile neither
// splits that row nor counts toward the organizations of its account.
func TestJWTIdentityIgnoresProfiles(t *testing.T) {
	logins := []struct{ id, token, account, org string }{
		{"a", jwtToken(t, map[string]any{"chatgpt_account_id": "codex-acct-fixture-D", "iat": 1}), "uuid-v", ""},
		{"b", jwtToken(t, map[string]any{"chatgpt_account_id": "codex-acct-fixture-D", "iat": 2}), "uuid-u", "org-1"},
		{"c", jwtToken(t, map[string]any{"chatgpt_account_id": "codex-acct-fixture-D", "iat": 3}), "uuid-u", "org-2"},
		{"d", "codex-plain-token-d", "uuid-u", ""},
		{"e", "codex-plain-token-e", "uuid-u", ""},
	}
	for _, want := range []map[string]string{ // row's first login → all its logins
		{"a": "abc", "d": "d"},
		{"a": "abc", "d": "de"},
	} {
		var pool []any
		var identities []Identity
		names := map[string]string{}
		for _, l := range logins[:len(want["a"])+len(want["d"])] {
			fp := SecretFingerprint(l.token)
			names[fp] = l.id
			pool = append(pool, poolEntry(map[string]any{"id": l.id, "access_token": l.token}))
			identities = append(identities, Identity{Fingerprint: fp, AccountUUID: l.account, OrganizationUUID: l.org})
		}
		out := Discover(Inputs{
			AuthStore:  authStore(map[string]any{"openai-codex": pool}, nil),
			Env:        map[string]string{},
			Identities: identities,
		})
		if len(out.Accounts) != len(want) {
			t.Fatalf("want rows %v, got %+v", want, out.Accounts)
		}
		for _, row := range out.Accounts {
			got := ""
			for _, fp := range row.Fingerprints {
				got += names[fp]
			}
			first := row.Credential.EntryID
			if got != want[first] || row.Key != "codex:"+keyHash("pool:openai-codex:"+first) {
				t.Fatalf("want rows %v, got %s holding %q: %+v", want, first, got, row)
			}
		}
	}
}

// --- distinct Anthropic accounts (acceptance guard) --------------------------

// The binding amendment: genuinely different accounts stay separate — three
// distinct Anthropic profile UUIDs are three rows.
func TestThreeDistinctClaudeUUIDsStaySeparate(t *testing.T) {
	tokens := []string{"sk-ant-oat01-distinct-A", "sk-ant-oat01-distinct-B", "sk-ant-oat01-distinct-C"}
	pool := make([]any, 0, len(tokens))
	var identities []Identity
	for i, token := range tokens {
		pool = append(pool, poolEntry(map[string]any{
			"id":           "claude-" + string(rune('1'+i)),
			"access_token": token,
		}))
		identities = append(identities, Identity{
			Fingerprint: SecretFingerprint(token),
			AccountUUID: "uuid-fixture-" + string(rune('A'+i)),
		})
	}
	out := Discover(Inputs{
		AuthStore:  authStore(map[string]any{"anthropic": pool}, nil),
		Env:        map[string]string{},
		Identities: identities,
	})
	claude := accountsForProvider(out, "anthropic")
	if len(claude) != 3 {
		t.Fatalf("three distinct profile UUIDs must stay three accounts, got %d", len(claude))
	}
}

// --- leak guard ----------------------------------------------------------------

// Raw JWT claim values are account-identifying: they must never cross the
// bridge boundary. The marshaled verdict carries only the hash.
func TestJWTClaimNeverCrossesTheBridge(t *testing.T) {
	const marker = "codex-acct-SECRETMARKER"
	token := jwtToken(t, map[string]any{"chatgpt_account_id": marker})
	out := Discover(Inputs{AuthStore: codexHome(t, token, token), Env: map[string]string{}})
	encoded, err := json.Marshal(out)
	if err != nil {
		t.Fatalf("marshal verdict: %v", err)
	}
	if strings.Contains(string(encoded), marker) {
		t.Fatal("raw JWT claim value leaked into the bridge output")
	}
	if strings.Contains(string(encoded), token) {
		t.Fatal("raw token leaked into the bridge output")
	}
}
