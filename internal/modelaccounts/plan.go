package modelaccounts

import (
	"sort"
	"strings"
)

// legacyZaiEnvEntry is the zai_wallet_channels key for the pre-pool install
// whose ZAI_API_KEY lives in secrets/zai.env. The adapter passes that key's
// fingerprint (never the secret) as Inputs.LegacyZaiEnvFingerprint.
const legacyZaiEnvEntry = "legacy-env"

// planChannels computes the account-key → Discord channel-id bindings for
// this tick. Pure function of injected state; the adapter owns the Discord
// I/O (create missing, rename, never delete).
//
// Rules:
//  1. every prior binding survives verbatim — including bindings for
//     accounts absent this tick, so an unlinked row's channel id is never
//     forgotten (the row itself is never deleted, and a returning account
//     re-adopts its channel instead of duplicating it);
//  2. legacy zai_wallet_channels bindings (keyed by pool entry id, or
//     "legacy-env" for the secrets/zai.env install) adopt the account key
//     derived from the same material, so existing installs keep their rows;
//  3. config channel_ids entries seed the first discovered account of
//     their provider — seeds, never duplicates, and never overriding an
//     existing binding.
//
// Seeds are applied in sorted legacy-key order so the verdict is byte-stable
// across ticks.
func planChannels(accounts []Account, in Inputs) map[string]string {
	channels := map[string]string{}
	for key, channelID := range in.PriorChannels {
		key = strings.TrimSpace(key)
		channelID = strings.TrimSpace(channelID)
		if key != "" && channelID != "" {
			channels[key] = channelID
		}
	}

	legacyWalletKeys := make([]string, 0, len(in.LegacyZaiWallets))
	for entryID := range in.LegacyZaiWallets {
		legacyWalletKeys = append(legacyWalletKeys, entryID)
	}
	sort.Strings(legacyWalletKeys)
	for _, entryID := range legacyWalletKeys {
		channelID := strings.TrimSpace(in.LegacyZaiWallets[entryID])
		entryID = strings.TrimSpace(entryID)
		if entryID == "" || channelID == "" {
			continue
		}
		var key string
		if entryID == legacyZaiEnvEntry {
			fp := strings.TrimSpace(in.LegacyZaiEnvFingerprint)
			if fp == "" {
				continue
			}
			key = "zai:" + keyHash("envsecret:"+fp)
		} else {
			key = "zai:" + keyHash("pool:zai:"+entryID)
		}
		if _, bound := channels[key]; !bound {
			channels[key] = channelID
		}
	}

	legacyIDKeys := make([]string, 0, len(in.LegacyChannelIDs))
	for provider := range in.LegacyChannelIDs {
		legacyIDKeys = append(legacyIDKeys, provider)
	}
	sort.Strings(legacyIDKeys)
	for _, provider := range legacyIDKeys {
		channelID := strings.TrimSpace(in.LegacyChannelIDs[provider])
		provider = strings.TrimSpace(provider)
		if provider == "" || channelID == "" {
			continue
		}
		for _, account := range accounts {
			if account.Provider != provider || account.Superseded {
				continue
			}
			if _, bound := channels[account.Key]; !bound {
				channels[account.Key] = channelID
			}
			break
		}
	}

	return channels
}
