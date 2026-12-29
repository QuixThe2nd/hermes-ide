# quota_channels

Discord voice-channel model quota display for **Codex**, **Kimi**, **z.ai**, and **Grok** under a **Providers** category. Renames configured voice channels with remaining quota percentages, a granular time-until-reset countdown (days at 2+ days out, then hours, then minutes) shown with the length of its window where the provider states one (`2h/5h`), rolling 7-day consumed tokens for Codex and z.ai, and pending usage-limit resets for Codex, Grok, and z.ai — all in the channel name. Codex, Kimi, and Grok each have one voice row; **z.ai has one row per credential-pool wallet** (`z.ai 1`, `z.ai 2`, …) keyed by the immutable pool entry id. Channels are ordered by this plugin's spendability score (see below), and the category label stays fresh between cron ticks.

## Discovery-driven rows (default)

With only `guild_id` + `category_id` configured, one tick reconciles the category to exactly the accounts Hermes can reach — one voice row per distinct account, no provider list to maintain. Discovery unions two sources:

- **Native Hermes linking** — `HERMES_HOME/auth.json` (`credential_pool.<provider>[]` and legacy `providers.<slug>.tokens`) plus `HERMES_HOME/.env` API keys.
- **LiteLLM linking** — the proxy's Admin `/model/info`, read with a separately configured admin credential (see `quota_channels.litellm` below). Model-group aliases collapse to the upstream account behind them; a caller/virtual key is never mistaken for an account.

Anthropic accounts are read via `GET https://api.anthropic.com/api/oauth/usage` (5-hour + weekly windows; the binding constraint wins the percentage) and de-duplicated across sources by `/api/oauth/profile` account UUID. Multiple accounts of one provider get stable numbered rows (`Claude`, `Claude 2`, …), the same rule z.ai wallets already used. An account whose quota read fails keeps its last-good reading with an error; a credential whose *first* read fails gets no row. A native credential whose read is rejected (401/403) is recorded auth-dead: it stops masking LiteLLM routes for its provider, and once a LiteLLM-served row for that provider reads successfully the dead native row is superseded — it keeps its channel, binding and last-good reading in state but is no longer refreshed, and returns if the replacement ever fails. Masked LiteLLM rows with no `api_base` and no credential are model aliases, never accounts, and masked routes for a provider native discovery already covers never double-count it. Rows are renamed in place — the plugin never deletes or recreates a channel, and an unlinked row stays untouched.

Each row reads `<label>: <remaining>% • <countdown>/<window length>`, e.g. `Claude a@example.org: 61% • 2h/5h` or `Codex: 98% • 7d/7d`. The percentage, the countdown and the length always describe the same window of the same response; the length is never guessed from the countdown or the provider. When the response does not state it, the row keeps the plain countdown, `4d left`:

| Provider | Where the length comes from |
|---|---|
| Anthropic | the window's key: `five_hour` or `seven_day` |
| Codex | `limit_window_seconds` on the displayed window |
| Kimi, direct or through LiteLLM | nowhere: Kimi does not state the length of the limits the row is chosen from, so it always keeps the plain countdown. A `limits[]` entry with the same reset time is a different limit |
| z.ai | `unit` × `number` on the displayed limit; unit 3 is hours, unit 6 is weeks, any other unit is unknown |
| Grok | start and end of the usage period (billing config field 8), when that period ends at the displayed reset |

**Kimi** states several limits: `usage`, and one per entry of `usages` (5-hour, monthly, …). It refuses requests as soon as any one of them is spent, so the row shows the limit with the least left, compared before rounding; of two equally spent limits it shows the one that resets later. An unreadable `usages` entry is skipped, while an unreadable `usage` is a read error.

Discovery, the Kimi reading, the countdown text and the row order run in a Go helper (`internal/modelaccounts`, built on demand and cached by source hash under `HERMES_HOME/cache/modelaccounts/`). If the helper is unavailable the tick falls back to the legacy config-driven 4-provider behaviour for that tick, whose names show the plain countdown. Kimi then reports a read error and its row stays as it was; the other providers keep working, and the rows keep the order they had.

```yaml
quota_channels:
  guild_id: "YOUR_GUILD_ID"
  category_id: "YOUR_CATEGORY_CHANNEL_ID"
  # optional: LiteLLM account discovery
  litellm:
    api: "https://litellm.internal"
    key_env: "LITELLM_ADMIN_KEY"      # env var NAME holding an admin key, never the key itself
    key_file: "secrets/litellm.env"   # optional: pin the exact HERMES_HOME-relative env file read with key_env
  enabled_providers:               # optional HIDE list only — never adds accounts
    grok: false
  verified_claude_emails:          # optional, native row key → verified display address
    "anthropic:0123456789abcdef": "team@example.org"
```

`channel_ids` entries are honoured once as seed bindings (an existing row adopts the first discovered account of its provider, so upgrades create no duplicates) and are unnecessary afterwards. Secrets never appear in state, logs, snapshots, or Discord.

For `Claude team@example.org: 75% • …`, match the channel ID to its native `anthropic:…` key in `quota_channels_state.json` → `modelaccount_channels`. Verify the address yourself before adding it: **the address is visible in Discord, tick results and saved readings**. Use a plain address (up to 64 bytes, dotted domain). It replaces the display number without changing the stored ordinal, channel binding, credential selection or account merging. The mapping survives a failed profile lookup and token rotation as long as the row key stays the same. Remove it to restore the default label on the next successful quota read and rename; failed reads keep the last good name.

The admin credential must resolve unambiguously. Without `key_file` the key is read from the merged env (`.env`, then `secrets/*.env` sorted, first wins); if the same `key_env` name holds **different** values in different files, the LiteLLM source degrades with an explicit `ambiguous <VAR> in <files>` error — set `key_file` to choose one — rather than silently using one file's secret. `key_file` must stay inside `HERMES_HOME`.

## LiteLLM quota endpoint (proxy side)

Production LiteLLM omits upstream secrets from Admin `/model/info`, so masked deployments are read through a small read-only endpoint that runs **inside the LiteLLM proxy**, where the deployment keys live (`plugins/quota_channels/litellm_quota_proxy.py`). It exposes exactly `GET /quota/routes/<route_id>` → `{"usage", "usages", "route_id"}`, authenticates with the proxy's master key, and denies everything else — unknown routes, non-GET methods, arbitrary paths, request-steered upstream URLs.

The endpoint does not interpret Kimi's reply. It relays `limit`, `used`, `remaining` and `resetTime` of `usage`, and `used_ratio` and `reset_time` of each `usages` entry (`usages` is absent when Kimi sends none), and drops every other upstream field. Hermes reads them with the same Go parser as a native Kimi key.

**Upgrade order: Hermes first, then the proxy module.** Hermes still accepts the older reply, `{"remaining", "reset_seconds", "route_id"}` with or without a stray `kimi_usage`, but that reading covers `usage` alone, so a spent month shows only once the module is updated too. An older Hermes rejects the new reply (`litellm route quota: invalid payload`) and keeps its last reading. Roll back in reverse: the proxy module first, then Hermes.

Deploy on the LiteLLM host:

1. **Bind-mount the module** next to the existing custom callbacks, e.g. `./litellm_quota_proxy.py:/app/litellm_quota_proxy.py` in the compose file.
2. **Add one callbacks entry** to the LiteLLM `config.yaml`:

   ```yaml
   litellm_settings:
     callbacks: ["litellm_quota_proxy.quota_channels_quota_hook"]
   ```

3. **Restart LiteLLM.** The hook mounts the route once during startup, before the router is populated; the route allowlist then rebuilds from the live deployment registry behind a short cache, so deployments added later (DB or file) become routable without another restart.

The route id is the deployment's `model_info.id` (falling back to the model name when no id is set) — DB and file deployments must keep ids that match what Hermes discovered. Upstream secrets never leave the proxy: they authorize the provider request in memory and are never logged, returned, or persisted. If `LITELLM_MASTER_KEY` is unset the endpoint is not mounted at all (fail closed) and every other LiteLLM route is untouched.

Verify after restart (never paste a real key into tickets or docs):

```bash
curl -fsS -H "Authorization: Bearer $LITELLM_MASTER_KEY" \
  "https://litellm.internal/quota/routes/<model_info.id>"
# {"usage": {"limit": "100", "remaining": "92", "resetTime": "..."}, "usages": {"limit_month_total": {"used_ratio": 0.4, "reset_time": "..."}}, "route_id": "<model_info.id>"}
```


## What it does

Each tick (typically every minute via cron):

1. **Quota gate** — provider API fetches run at most every `quota_interval_seconds` (default 30 minutes) unless forced. State lives in `HERMES_HOME/quota_channels_state.json`.
2. **On a quota run** — fetch all enabled providers, rename their voice channels (quota + token segment where supported), sort by score (descending, see below), and save state.
3. **Every tick** — update the Providers category name once with the absolute local timestamp of the last successful quota run and either the next scheduled run time or `Due` when the interval has elapsed. Format: `Providers • <day/month hour:minam/pm> • Next: <hour:minam/pm|Due>`.

Silent success for the headless CLI; failures print `quota-channels: <message>` and exit 1.

## Channel ordering

Voice channels are ordered by **quota_channels' own spendability policy**: healthy entries sort by descending

`score = (quota_frac × 168/hours_remaining + Σ_credits 168/hours_credit_expires) × rate_24h × rate_1h`

where the uptime factors come from the reliability ledger (`HERMES_HOME/fallback_quota_reorder_reliability.jsonl`) with its usual sample thresholds — a provider with too few samples stays neutral at 1.0. The score includes **pending usage-limit resets for Codex, Grok, and z.ai**: each pending reset adds one full wallet on **its own expiry clock**, so a `0% • 1 reset in 1h` row outranks a `100% • 7d left` one. For Codex and z.ai the per-credit clocks come from the precise state row (`reset_expiry_horizons`) — two credits expiring in 3d and 9d score `168/72 + 168/216`, never `2 × 168/72`; the single `in <t>` countdown the channel shows is the **earliest** expiry and is display-only. Grok reports one soonest token expiry, which each of its resets spends on (the legacy single-clock shape — also what a Codex or z.ai row without the richer list keeps meaning). A reset whose expiry is unknown adds nothing to the score — the usage-reset countdown is never borrowed as a stand-in, because urgency would not be measurable — but it still renders as a count and still keeps a 0% wallet out of the low-quota sink. The reset counts, the display expiry, and the per-credit horizons are persisted in `quota_channels_state.json` alongside each reading (`reset_count`, `reset_expiry_seconds`, `reset_expiry_horizons`) so scoring uses precise per-credit state rather than rounded channel-name countdowns; rows without a resets API keep the remaining term alone. Entries below 5% with no pending resets sink behind all healthy entries (still by score among themselves) — a 0% wallet with a pending reset is treated as spendable capacity and stays healthy — and ties keep the spec order (Codex, Kimi, z.ai, Cursor, Grok). Quota keys map to routing providers `codex→openai-codex`, `kimi→kimi-coding`, `zai→zai`, `grok→xai-oauth`. The current primary model stays in the display and simply sorts by its own score.

Every row takes its place by its own score, whichever provider it belongs to: `Claude 3` can sit above Codex while `Claude 1` sits below it. Low-quota rows go last, and equal scores keep the provider's label-number order. Discord shows channels that share a position by channel id, so a reorder also gives every channel in the category its own position; when the wall already reads right, nothing is sent. Other channels in the category keep their place and channels outside it are never moved. Rows that render nothing (operator-hidden providers, auth-dead accounts superseded by a working LiteLLM route) take no slot and are never created, moved, or deleted.

## Configuration

Add a `quota_channels:` section to `config.yaml`:

```yaml
quota_channels:
  guild_id: "YOUR_GUILD_ID"
  category_id: "YOUR_CATEGORY_CHANNEL_ID"
  quota_interval_seconds: 1800   # optional, default 1800 (30 min)
  post_quota_delay_seconds: 31   # deprecated; ignored (kept for backward compatibility)
  channel_ids:
    codex: "VOICE_CHANNEL_ID"
    kimi: "VOICE_CHANNEL_ID"
    zai: "VOICE_CHANNEL_ID"
    grok: "VOICE_CHANNEL_ID"
  enabled_providers:             # optional; default = every wired row
    codex: true
    kimi: true
    zai: true
    grok: true
```

`enabled_providers` may also be a list, e.g. `["codex", "kimi"]`.

**Upgrade note:** a config that still carries a `channel_ids.openrouter` entry (the retired virtual row) keeps validating and running unchanged; the leftover key activates nothing and can be deleted whenever convenient.

**Upgrade note:** Updating the plugin automatically enriches existing quota channels for Codex and z.ai with a `<compact> tok/7d` segment — no config changes required.

**Upgrade note (1.4.0):** Multiple Z.AI credentials in `auth.json` `credential_pool.zai` each get their own numbered voice row. On first run with extra wallets, the legacy `channel_ids.zai` channel binds to the first wallet (stable pool order after in-memory key dedupe); additional wallets get new voice channels under `category_id`. Ordinal numbers bind once to entry ids in `quota_channels_state.json` and are never reclaimed. `readings.zai` remains a single alias for the best currently spendable wallet so consumers that need one z.ai reading can use that wallet directly.

## Rolling 7-day token enrichment

Codex, Kimi, and Grok each have **one** voice row. For Codex and z.ai the channel name includes quota fields plus a rolling 7-day token total between the percentage segment and the reset countdown, e.g. `Codex: 99% • 2.2B tok/7d • 7d left` and `z.ai 2: 74% • 250.0M tok/7d • 4d left`. Kimi and Grok have no account-wide consumed-token API; their channels stay quota-only and make **no** token-related HTTP request.

| Provider | Source | Notes |
|----------|--------|-------|
| Codex | `GET …/wham/profiles/me` → sum latest 7 calendar-day `stats.daily_usage_buckets` | Stats may lag ~1 day (`stats_as_of`); OAuth refresh on 401 |
| z.ai | `GET …/model-usage` with UTC `startTime`/`endTime` as `yyyy-MM-dd HH:mm:ss` | HTTP 200 with empty body is an error, not zero |
| Kimi, Grok | — | Quota-only channel names; no token HTTP call |

If a token fetch fails, the channel is still renamed with fresh quota data. When the current name already contains a parseable `tok/7d` segment, that segment is preserved; otherwise the name is quota-only. Token failures never block other providers, sorting, or the category update. Quota fetch failures leave that channel completely unchanged.

Enable the toolset for sessions that should call the tool:

```bash
hermes tools   # enable "Quota Channels" / quota_channels
```

## Pending usage-limit resets

Codex, Grok, and z.ai channel names end with a count of still-unused manual usage-limit resets plus, when known, when the soonest one expires:

- Codex — `Codex: 100% • 7d left • 1 reset in 22d`
- Grok — `Grok: 46% • 3d left • 1 reset in 2d` (second gRPC-web call to `ConsumerUiSvc/GetRemainingResets`)
- z.ai — `z.ai: 0% • 4d left • 1 reset in 30d` (read-only `GET …/biz/customer-package-reset/list?targetType=PERSONAL` with the same raw `Authorization` key as the usage read; the mutating `…/use` endpoint is never called)

Codex reads two payloads. `rate_limit_reset_credits` in the `wham/usage` response gives the available total; when that total is nonzero, `GET …/wham/rate-limit-reset-credits` — the same authenticated Codex path, with the usual OAuth refresh on 401 — gives the per-credit detail behind it. Only credits with `reset_type: codex_rate_limits`, `status: available`, **and** an `expires_at` still in the future count; a credit whose readable `expires_at` has already passed cannot be spent, so it is neither counted nor scored. Each counted credit's own future expiry is preserved (`reset_expiry_horizons` in the state reading, earliest first) so the score spends every credit on its own clock; the countdown shown in the channel name is the earliest of them — a compact display, never a clock the whole stack shares. The details payload wins over the usage total, so a credit that is not genuinely spendable for Codex is not counted.

z.ai matches its reset cards to the quota window the row represents: the usual weekly row (usage-limit `unit: 6`) counts `weekResets` — a weekly reset refills both the weekly and the 5h window — while a payload whose longest window is the 5h one (`unit: 3`) counts `fiveHourResets`, so a 5h-only reset is never scored as a weekly full wallet. Only cards with `available: true` and an `expireTime` still in the future count; the naive `YYYY-MM-DD HH:MM:SS` expiry is Z.AI platform time, read consistently as UTC+8 (Singapore/China). Each usable card keeps its own expiry horizon for the score, exactly like Codex credits.

A failed or unparseable resets lookup never fails the provider's tick: Codex keeps the count from the usage payload and drops the countdown, z.ai drops the segment and persists no reset fields (both recorded as `reset_error` in debug JSON), Grok falls back to `0 resets`, and the channel is still renamed with fresh quota data. A credit whose expiry is missing or malformed is still counted, but renders without a countdown and scores no reset term — the quota window is never used as a stand-in clock.

## Credentials (never commit real values)

| Provider | Location | Notes |
|----------|----------|-------|
| Discord bot | `HERMES_HOME/secrets/discord.env` | `DISCORD_BOT_TOKEN=` |
| Kimi | `HERMES_HOME/.env` | `KIMI_API_KEY=` |
| z.ai | `HERMES_HOME/secrets/zai.env` **or** `HERMES_HOME/auth.json` `credential_pool.zai[]` | `ZAI_API_KEY=` (raw Authorization header) when the pool is empty; one wallet row per pool entry (immutable `id`) when the pool is populated. Duplicate exact runtime keys are deduped in memory only (first id wins). |
| Codex | `HERMES_HOME/auth.json` | `providers.openai-codex.tokens` (OAuth refresh on 401) |
| Grok | `HERMES_HOME/auth.json` | `providers.xai-oauth.tokens` (OAuth refresh once on 401) |

## Cron setup

Run every minute without invoking the agent. Use an absolute path to `run.py` so the script bootstraps repo imports from any working directory; `python3 -m plugins.quota_channels.run` only works from the repo root (or with `PYTHONPATH` set).

```bash
hermes cron add \
  --schedule "every 1m" \
  --script "python3 /path/to/hermes-agent/plugins/quota_channels/run.py" \
  --no-agent \
  --name "quota-channels"
```

Force a quota fetch on one run:

```bash
python3 /path/to/hermes-agent/plugins/quota_channels/run.py --force-quota
```

Debug JSON on success:

```bash
python3 /path/to/hermes-agent/plugins/quota_channels/run.py --debug
```

## Collection-only mode (no Discord)

`--collect-only` runs the same provider collectors and Z.AI wallet enumeration without any Discord token, guild/category/channel IDs, renames, channel reconciliation or Discord requests. The `quota_channels` config section validates without Discord fields in this mode (`guild_id`/`category_id`/`channel_ids` stay optional); the legacy Discord tick keeps requiring them and is unchanged.

```bash
python3 /path/to/hermes-agent/plugins/quota_channels/run.py --collect-only --debug
python3 /path/to/hermes-agent/plugins/quota_channels/run.py --print-snapshot
```

Collection is interval-gated by the same `quota_interval_seconds` (`--force-quota` bypasses), tracked in its own state file `HERMES_HOME/quota_channels_collector.json` — it never advances the Discord tick's `last_quota_success`. Wallet ordinals stay shared with the Discord tick so `z.ai N` names the same credential in both surfaces; Discord channel mappings are passed through untouched.

The snapshot (also returned by `plugins.quota_channels.collector.read_snapshot(config)`, schema version 1) is the read contract for display consumers:

- `providers.<key>` and `wallets[]` entries carry `status` (`fresh` / `stale` / `error` / `unknown` / `disabled`), `collected_at`, `attempted_at`, `age_seconds`, `stale`, a sanitized `error`, and last-good `data`.
- `data` holds `pct`, `reset_seconds`, absolute `reset_at`, optional `reset_count`, `reset_expiry_seconds`, per-credit `reset_expiry_horizons` plus absolute `reset_expiry_at`, and `tokens_7d`.
- A failed refresh reports `error` and retains the previous reading with its age — a failure is never persisted as zero quota. Readings older than `stale_after_seconds` (2× the interval) report `stale`; providers never successfully collected report `unknown`.
- Top-level `last_collect_attempt` / `last_collect_success` / `next_collect_due_at`, `zai_pool_unreadable`, and a sanitized `state_error` cover the file itself. No credentials ever appear in the state file or snapshot.

## Tool

When the `quota_channels` toolset is enabled, the model may call:

- **`quota_channels_tick`** — one tick; optional `force: true` bypasses the quota gate.

Returns compact JSON, e.g. `{"success":true,"did_quota":true,"providers":{...},"category":"renamed","sorted":false}`.

When Grok's billing config omits the usage ratio (proto3 default 0) and carries a valid current usage-period marker (config field 8 type 1 or 2) with a valid reset timestamp, the Grok voice channel is renamed to `Grok: 100% • Nd left • 0 resets`. If the ratio is absent without that evidence, the provider fails honestly with an error instead of fabricating a percentage.

Per-provider failures are isolated: a failing provider appears as `{"error": "..."}` under `providers` in debug JSON and does not block other providers. If every provider fails on a quota run, state is not advanced and channel sorting is skipped.
