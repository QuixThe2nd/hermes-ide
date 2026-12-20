package modelaccounts

import "testing"

// --- operator hide-list ------------------------------------------------------

func twoProviders() Inputs {
	return Inputs{
		AuthStore: authStore(map[string]any{
			"kimi": []any{poolEntry(map[string]any{"id": "k1", "access_token": "sk-kimi-AAA"})},
			"zai":  []any{poolEntry(map[string]any{"id": "z1", "access_token": "zai-key-one"})},
		}, nil),
		Env: map[string]string{},
	}
}

func hiddenProviders(out Outputs) []string {
	var hidden []string
	for _, acct := range out.Accounts {
		if acct.Hidden {
			hidden = append(hidden, acct.Provider)
		}
	}
	return hidden
}

// No hide-list configured: everything is visible.
func TestHideListAbsentShowsEverything(t *testing.T) {
	out := Discover(twoProviders())
	if len(hiddenProviders(out)) != 0 {
		t.Fatalf("no hide-list must hide nothing, got %+v", hiddenProviders(out))
	}
}

// Map form: only an explicit false hides; absent providers stay visible.
func TestHideListMapHidesOnlyExplicitFalse(t *testing.T) {
	in := twoProviders()
	in.EnabledProviders = map[string]any{"grok": false}
	out := Discover(in)
	if len(hiddenProviders(out)) != 0 {
		t.Fatalf("an unrelated false entry must hide nothing, got %+v", hiddenProviders(out))
	}

	in.EnabledProviders = map[string]any{"kimi": false}
	out = Discover(in)
	got := hiddenProviders(out)
	if len(got) != 1 || got[0] != "kimi" {
		t.Fatalf("explicit false must hide exactly kimi, got %+v", got)
	}
}

// List form (legacy): absence from the list hides.
func TestHideListLegacyListHidesAbsentProviders(t *testing.T) {
	in := twoProviders()
	in.EnabledProviders = []any{"kimi"}
	out := Discover(in)
	got := hiddenProviders(out)
	if len(got) != 1 || got[0] != "zai" {
		t.Fatalf("legacy list must hide the unlisted provider, got %+v", got)
	}
}

// A hidden account keeps its key, ordinal and channel binding so unhiding
// re-adopts the same row instead of creating a new one.
func TestHiddenAccountKeepsIdentityAndBinding(t *testing.T) {
	in := twoProviders()
	in.EnabledProviders = map[string]any{"kimi": false}
	in.PriorChannels = map[string]string{"kimi:" + keyHash("pool:kimi:k1"): "c-kimi"}
	out := Discover(in)

	var kimi *Account
	for i := range out.Accounts {
		if out.Accounts[i].Provider == "kimi" {
			kimi = &out.Accounts[i]
		}
	}
	if kimi == nil || !kimi.Hidden {
		t.Fatalf("kimi must be present and hidden, got %+v", out.Accounts)
	}
	if kimi.Key == "" || kimi.Ordinal == 0 {
		t.Fatalf("hidden account keeps key and ordinal, got %+v", kimi)
	}
	if out.Channels[kimi.Key] != "c-kimi" {
		t.Fatalf("hidden account keeps its channel binding, got %+v", out.Channels)
	}
}

// Malformed hide-list values hide nothing (fail visible, never silent-drop).
func TestHideListMalformedShowsEverything(t *testing.T) {
	in := twoProviders()
	in.EnabledProviders = "kimi"
	out := Discover(in)
	if len(hiddenProviders(out)) != 0 {
		t.Fatalf("a malformed hide-list must hide nothing, got %+v", hiddenProviders(out))
	}
}
