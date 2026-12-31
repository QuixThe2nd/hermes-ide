package modelaccounts

import (
	"testing"
)

// --- channel plan ------------------------------------------------------------

// Prior bindings survive verbatim — including a binding for an account that
// is gone this tick. Forgetting it would orphan the row's channel id and
// force a duplicate channel when the account returns.
func TestPlanChannelsPreservesPriorBindings(t *testing.T) {
	out := Discover(Inputs{
		AuthStore: authStore(map[string]any{
			"zai": []any{poolEntry(map[string]any{"id": "e1", "access_token": "zai-key-one"})},
		}, nil),
		Env: map[string]string{},
		PriorChannels: map[string]string{
			"zai:" + keyHash("pool:zai:e1"):   "c-live",
			"zai:" + keyHash("pool:zai:gone"): "c-gone",
		},
	})
	key := "zai:" + keyHash("pool:zai:e1")
	if out.Channels[key] != "c-live" {
		t.Fatalf("prior binding must survive, got %+v", out.Channels)
	}
	if out.Channels["zai:"+keyHash("pool:zai:gone")] != "c-gone" {
		t.Fatalf("binding for an absent account must survive, got %+v", out.Channels)
	}
}

// Blank keys or channel ids in persisted state never enter the plan.
func TestPlanChannelsSkipsBlankEntries(t *testing.T) {
	out := Discover(Inputs{
		AuthStore: authStore(nil, nil),
		Env:       map[string]string{},
		PriorChannels: map[string]string{
			"":          "c-nokey",
			"zai:x":     "",
			"  zai:y  ": "  c-padded  ",
		},
	})
	if _, ok := out.Channels[""]; ok {
		t.Fatalf("blank key must be skipped, got %+v", out.Channels)
	}
	if _, ok := out.Channels["zai:x"]; ok {
		t.Fatalf("blank channel id must be skipped, got %+v", out.Channels)
	}
	if out.Channels["zai:y"] != "c-padded" {
		t.Fatalf("entries must be trimmed, got %+v", out.Channels)
	}
}

// A config channel_ids entry binds the first discovered account of its
// provider (lowest key after the stable sort) and never overrides an
// existing binding — seeds, never duplicates.
func TestPlanChannelsSeedsLegacyChannelIDs(t *testing.T) {
	doc := authStore(map[string]any{
		"kimi": []any{
			poolEntry(map[string]any{"id": "a", "access_token": "sk-kimi-AAA"}),
			poolEntry(map[string]any{"id": "b", "access_token": "sk-kimi-BBB"}),
		},
	}, nil)

	out := Discover(Inputs{
		AuthStore:        doc,
		Env:              map[string]string{},
		LegacyChannelIDs: map[string]string{"kimi": "c-legacy-kimi"},
	})
	first := "kimi:" + keyHash("pool:kimi:a")
	second := "kimi:" + keyHash("pool:kimi:b")
	if first > second {
		first, second = second, first
	}
	if out.Channels[first] != "c-legacy-kimi" {
		t.Fatalf("legacy channel id must seed the first account, got %+v", out.Channels)
	}
	if _, ok := out.Channels[second]; ok {
		t.Fatalf("the second account must not be seeded, got %+v", out.Channels)
	}

	// A prior binding for the first account wins over the seed.
	out = Discover(Inputs{
		AuthStore:        doc,
		Env:              map[string]string{},
		PriorChannels:    map[string]string{first: "c-prior"},
		LegacyChannelIDs: map[string]string{"kimi": "c-legacy-kimi"},
	})
	if out.Channels[first] != "c-prior" {
		t.Fatalf("prior binding must beat the seed, got %+v", out.Channels)
	}
}

// A channel_ids entry for a provider with no discovered account binds
// nothing — the seed waits for the account to appear.
func TestPlanChannelsSeedWaitsForAccount(t *testing.T) {
	out := Discover(Inputs{
		AuthStore:        authStore(nil, nil),
		Env:              map[string]string{},
		LegacyChannelIDs: map[string]string{"kimi": "c-legacy-kimi"},
	})
	if len(out.Channels) != 0 {
		t.Fatalf("no account, no binding, got %+v", out.Channels)
	}
}

// Legacy zai_wallet_channels (keyed by pool entry id) adopt the account key
// derived from the same entry id, so existing installs keep their rows.
func TestPlanChannelsAdoptsLegacyZaiWalletBindings(t *testing.T) {
	out := Discover(Inputs{
		AuthStore: authStore(map[string]any{
			"zai": []any{poolEntry(map[string]any{"id": "w1", "access_token": "zai-key-one"})},
		}, nil),
		Env:              map[string]string{},
		LegacyZaiWallets: map[string]string{"w1": "c-zai-wallet"},
	})
	key := "zai:" + keyHash("pool:zai:w1")
	if out.Channels[key] != "c-zai-wallet" {
		t.Fatalf("legacy wallet binding must adopt the account key, got %+v", out.Channels)
	}
}

// The legacy-env wallet binds via the injected fingerprint of the
// secrets/zai.env key — the secret itself never crosses the bridge.
func TestPlanChannelsAdoptsLegacyEnvWalletByFingerprint(t *testing.T) {
	fp := FingerprintPrefix + "0123456789abcdef"
	key := "zai:" + keyHash("envsecret:"+fp)

	withFP := Discover(Inputs{
		AuthStore:               authStore(nil, nil),
		Env:                     map[string]string{},
		LegacyZaiWallets:        map[string]string{legacyZaiEnvEntry: "c-zai-env"},
		LegacyZaiEnvFingerprint: fp,
	})
	if withFP.Channels[key] != "c-zai-env" {
		t.Fatalf("legacy-env binding must adopt the env-secret key, got %+v", withFP.Channels)
	}

	// Unreadable env file (no fingerprint): the binding is skipped, never
	// guessed.
	withoutFP := Discover(Inputs{
		AuthStore:        authStore(nil, nil),
		Env:              map[string]string{},
		LegacyZaiWallets: map[string]string{legacyZaiEnvEntry: "c-zai-env"},
	})
	if len(withoutFP.Channels) != 0 {
		t.Fatalf("missing fingerprint must skip the legacy-env binding, got %+v", withoutFP.Channels)
	}
}

// Seeds and adoptions never overwrite a prior binding for the same key.
func TestPlanChannelsNeverOverridesExistingBinding(t *testing.T) {
	walletKey := "zai:" + keyHash("pool:zai:w1")
	out := Discover(Inputs{
		AuthStore: authStore(map[string]any{
			"zai": []any{poolEntry(map[string]any{"id": "w1", "access_token": "zai-key-one"})},
		}, nil),
		Env:              map[string]string{},
		PriorChannels:    map[string]string{walletKey: "c-prior"},
		LegacyZaiWallets: map[string]string{"w1": "c-zai-wallet"},
		LegacyChannelIDs: map[string]string{"zai": "c-legacy-zai"},
	})
	if out.Channels[walletKey] != "c-prior" {
		t.Fatalf("prior binding must win over wallet adoption and seed, got %+v", out.Channels)
	}
}

// A superseded (auth-dead, rendered-by-litellm) account must not claim the
// legacy config channel_ids seed: the seed binds the row that will actually
// render — the working LiteLLM-served account of the same provider.
func TestPlanChannelsSeedSkipsSupersededAccount(t *testing.T) {
	accounts := []Account{
		{Key: "kimi:nativedead", Provider: "kimi", Superseded: true},
		{Key: "kimi:litellmroute", Provider: "kimi"},
	}
	channels := planChannels(accounts, Inputs{
		LegacyChannelIDs: map[string]string{"kimi": "c-legacy-kimi"},
	})
	if channels["kimi:litellmroute"] != "c-legacy-kimi" {
		t.Fatalf("seed must bind the rendered account, got %+v", channels)
	}
	if _, bound := channels["kimi:nativedead"]; bound {
		t.Fatalf("superseded account must not take the seed, got %+v", channels)
	}
}
