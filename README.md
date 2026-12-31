<p align="center">
  <img src="assets/banner.png" alt="Mesmer" width="100%">
</p>

# Mesmer ☤

**Mesmer is an opinionated IDE, forked from Hermes Agent by Nous Research.**

It started as a fork of [Hermes Agent](https://github.com/NousResearch/hermes-agent). It is no longer tracking it. We are stripping Hermes for parts.

## Divergence

<!-- divergence-badges:start -->
**mesmer**

![gone](https://img.shields.io/badge/gone-63%25-blue) ![new](https://img.shields.io/badge/new-29%25-blue) ![delta](https://img.shields.io/badge/delta-4.1_deleted_per_1_added,_48%25_smaller-blue)

- 63% of the original code is gone
- 29% of the code it has now is new
- 4.1 deleted per 1 added, 48% smaller

**upstream hermes**

![gone](https://img.shields.io/badge/gone-18%25-orange) ![new](https://img.shields.io/badge/new-44%25-orange) ![delta](https://img.shields.io/badge/delta-3.5_added_per_1_deleted,_46%25_larger-orange)

- 18% of the original code is gone
- 44% of the code it has now is new
- 3.5 added per 1 deleted, 46% larger

Code means py/ts/tsx/js/jsx/mjs/cjs/css/scss/vue/rs/go/sh, not tests, compared with the last commit both trees still share.
<!-- divergence-badges:end -->

## What we're doing

Hermes is a good agent buried under a lot of code. Our goal is to remove the majority of it and end up with something that is:

- **Faster** — fewer layers between your message and the model.
- **Smarter** — a preconfigured, wheels-included agent that is useful on day one, not after a week of wiring.
- **Cheaper** — less prompt, fewer tokens, cache that stays warm.
- **Smaller** — one subsystem replaced at a time, deleted once its replacement works. Code that doesn't earn its place goes.

We keep the parts that work until their replacement is ready. We don't need a full rewrite to start improving it, and we don't pretend moved code is new code — substantial inherited implementation still exists today. The direction is an independent harness with none of it left.

## Opinions

- **Discord first.** Discord is the operator surface, not just another adapter. Your home server is mission control. Mentions arrive as readable names — `@Alice (<@111>)`, not a raw `<@111>` token or a hole where the bot itself was named — and auto-thread titles read the same way, so the agent always knows who was mentioned and can ping them back. When one message mentions several Mesmer bots, the losers of Discord's one-thread-per-message race adopt the winner's thread and answer there instead of dropping the request. In your home server's `#outbox` you just write: no mention needed, and each message gets its own thread. Edit a message you already sent and the conversation rolls back to that point and answers the new text.
- **Promises get a thread.** Ask for a reminder, or to be told when something is done, and it becomes a tracked task with its own thread in `#tasks`, tagged with its state. Reminders fire from the task record without a model call, and Mesmer tracks its own long jobs there too.
- **Tool calls say what they're for.** Progress lines show the agent's own short description, for MCP tools as well as built-in ones: `Counting Gmail messages by sender`, not `mcp__browse__execute`. Text Mesmer adds for this is never sent to the MCP server.
- **Code is delegated, not written in chat.** Coding lanes (Claude Code and friends) do the work; the agent plans, verifies, and publishes.
- **Background work starts right away.** There is no limit on how many delegated jobs run at once, so none is refused or queued because others are running.
- **Delegated coding agents own the codebase.** They merge duplicates, fix related bugs, and keep adjacent cleanups in separate tested commits.
- **Quiet checks stay quiet.** A no-change cron reply is still suppressed when the sign-off emoji shares the marker's line; a report that merely ends in the token still delivers.
- **Turns wait out the weather.** A provider rate-limit storm no longer kills the turn: once regular retries end on a 429, the turn keeps waiting inside a week-scale rate-limit window (`agent.rate_limit_retry_window_seconds`) — provider reset-time first, one visible status line per wait, `/stop` still aborts instantly — and a rate-limited goal judge fails open instead of pausing the goal. `0` restores the legacy fast-fail.
- **Coming back to an old chat costs less.** Providers forget a chat's prompt after a few minutes to an hour, so the first message after a break pays for all of it again. Before that message is sent, Mesmer swaps large tool results from earlier in the chat for one-line notes. Nothing is lost: each note says how the agent can read the full text back. While the provider could still remember the chat, nothing changes. If your provider caches by itself, `prompt_caching.automatic_cache_lifetime_seconds` says how long it remembers. `compression.trim_after_cache_expiry: false` turns this off.
- **Batteries included.** Tooling, pipelines and integrations live in this tree. Upstream ships slim; we ship ready.
- **No upstream sync.** NousResearch/hermes-agent is ancestry, not an update source. Differences are intentional.

## Install

```bash
curl -fsSL https://raw.githubusercontent.com/QuixThe2nd/mesmer/main/scripts/install.sh | bash
```

Then `mesmer setup`, make a Discord server for you and your bot, and run `/sethomeserver`. `hermes` runs the same program.

Updating from Hermes IDE? Each existing profile's agent corrects the old name and repository address in its own memories once, after a backup. Set `memory.rename_update: false` in `config.yaml` before updating to skip it.

Slash commands are shared across the CLI and every messaging platform: `/model` with no
arguments lists the active model and what you can switch to; `/model <name>` switches to it
for the session (`--global` persists the choice).

## More

- [FEATURES.md](FEATURES.md) — the long version: every subsystem, flag and behaviour.
- [AGENTS.md](AGENTS.md) — how to work in this codebase.
- [Issues](https://github.com/QuixThe2nd/mesmer/issues)

## License

MIT — see [LICENSE](LICENSE). Built on the foundation laid by [Nous Research](https://nousresearch.com) and the Hermes contributors; their history, license and attribution notices are retained.
