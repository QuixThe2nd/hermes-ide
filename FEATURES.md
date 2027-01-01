<p align="center">
  <img src="assets/banner.png" alt="Mesmer" width="100%">
</p>

# Mesmer ☤

Mesmer is an independently maintained fork of [Hermes Agent](https://github.com/NousResearch/hermes-agent), building a developer-focused agent harness with extra tooling and gateway behaviour.

## Diverging from upstream

This repository is no longer kept in sync with NousResearch/hermes-agent. Automatic upstream imports have stopped, and Mesmer follows its own development direction. Updates come from this repository, or an explicitly configured origin, rather than pulling in Nous changes. Differences from upstream are intentional, not a backlog to catch up on.

The plan is to replace the inherited implementation one subsystem at a time while keeping the application usable. Starting from a working agent lets us preserve useful behaviour and test replacements against real workflows, instead of rebuilding everything and rediscovering the same edge cases. We keep what works until its replacement is ready; we do not need a complete rewrite before we can improve the system.

The long-term goal is an independent harness with no remaining upstream implementation code. That is a direction, not a claim about today's codebase: substantial inherited code remains, and moving or renaming it does not make it a new implementation. Features, configuration and architecture will increasingly differ, so upstream documentation and compatibility should not be assumed to carry over unchanged.

Nous Research and the Hermes contributors built the foundation this project started from. We retain that history and the applicable license, copyright and attribution notices as the codebase evolves.

Stock Hermes needs a lot of config. It does not arrive wheels-included, so you spend a long time wiring providers, channels, memory, notifications, a home server, and skills before it feels like a working assistant. A fresh Hermes also starts off stupid, and it only slowly learns: skills from experience, memory of who you are, your conventions, the shape of your homelab. Learning is the point of Hermes, but day one is bare.

This repo is part of an effort to build a preconfigured, **wheels-included** Hermes. The tooling lives in the tree, the dev pipelines come prebuilt, and capability that makes the out-of-box experience better belongs here instead of in a pile of private scripts. Upstream keeps its repo slim and ships capability externally, Debian to this fork's Ubuntu; this fork is deliberately the opposite. So on top of the agent you get the machinery around it: coding lanes, a Discord home server, model quota routing, safer restarts, and the small things you normally discover after losing an afternoon. Most of it exists to cut down on wiring and checking.

The biggest piece of that machinery is Discord. This fork is **Discord First**: Discord isn't just another gateway adapter here, it is the primary operator surface, where the work gets driven from. Slack, WhatsApp, Signal, and the CLI also work. Discord is where the house is. An optional per-channel response gate (OpenRouter Decisions, provider `jev`) decides whether unprompted messages deserve an answer, and its judge sees the bot's own recent replies too, so follow-ups to an ongoing conversation are recognized instead of denied. Its three confidence cutoffs (`addresses_bot_min`, `continues_bot_thread_min`, `noise_max`) are settable per profile — defaults keep the historical behavior exactly. A sibling reaction gate, scoped and switched on separately, asks the same judge which single whitelisted emoji fits each eligible message and adds it when the combined probability of "no reaction" and "no fitting emoji" stays strictly below one half, or when one emoji's probability strictly outscores the runner-up emoji's by more than five times — reacting without ever speaking. That decision rule is a `decision_formula` key: a small comparison-only expression over the abstention mass, the top two emoji probabilities and the whitelist size, interpreted safely (never evaluated as code), so operators can tighten the boundary or change the runaway ratio without a code change. Edits to either gate's config block are picked up live, so channels, cutoffs, the whitelist and the formula can change without a restart. The live read resolves each block exactly as a reconnect would — managed-scope pins and all supported spellings included — and an invalid edit keeps that gate running as it was until a valid one lands, without holding back the other. In a listed channel's threads, both gates stay silent until the bot has already participated in the thread (`threads_require_membership`, on by default and settable per gate).

## Discord First

Start with a home server: a new Discord server for just you and your bot, then run `/sethomeserver`. Consider it mission control. Mesmer builds the whole house in one pass: Notifications, Lounges, Memories, Providers, and Speeds, with Notifications at the top. Moving an existing home server needs confirmation, because even Discord layout changes have somehow acquired paperwork.

The home_server plugin keeps that layout in sync. It checks at most hourly, but the template fingerprint bypasses the wait when the layout changes, so new or reordered channels appear straight away. It is idempotent, keeps categories and channels in template order (the quota rows are ordered by score instead), never deletes anything, renames legacy Models or Quotas, Chat, and Honcho Memory categories to Providers, Lounges, and Memories in place, and does not clobber existing home, notification, or rename targets. A provider set to `false` in `quota_channels.enabled_providers` gets no channel in Providers.

Notifications get their own category instead of cluttering the lounges: `#model-fallback`, `#gateway-restarts`, and `#other`. The restarts channel doubles as a session counter: `#gateway-restarts` becomes `agents-N` while Mesmer is running and `restarting-N-agents` while it drains, so you can see how many sessions are alive without opening another dashboard.

Conversation uses an email-inspired structure. Chat lives in `#inbox` and `#outbox`. The outbox is where you start conversations and threads: just write there, no mention needed, and each message gets its own thread. The inbox contains conversations initiated by your agent. Agents can start conversations at any time using a tool, a post-run hook, or a cronjob, and they get another cronjob registered that automatically modifies how conversations are started, so your agent can give itself creative freedom. The goal of the inbox is to give your agent an outlet for unsolicited advice.

Tracked tasks live in `#tasks` under Lounges. When you ask Mesmer to remind you of something, keep track of it, or tell you when something is done, the `track_task` tool creates a durable task with its own thread there — a forum channel, so each thread's state shows as a tag (Reminder, Waiting on someone, Working, Needs you, Broken), falling back to a text channel with the state on its starter message where a guild cannot do forums. Task messages show times in each reader's own time zone. A gateway background loop posts due reminders straight from the task record — no cron job, no model call — repairs archived or deleted threads, and flags broken linked cron jobs. A ping that wants something from you says what, links to where to do it (the thread itself if there is no better place), and says what to reply there. A task flagged because its job is paused, disabled, or unavailable clears as soon as the job is seen to be otherwise; one flagged because the job failed or stalled clears only after a later run succeeds, and one that could not deliver after a later delivery. When several causes pile up, each is pinged once and all of them must be settled; the thread lists those that hold now together with those still waiting for a good run. Replies in a task's thread reach Mesmer without a mention, including in threads the loop had to rebuild. Reminders fire exactly once even across gateway restarts and duplicate deliveries. A watcher job created for a task is removed with the last open task that links it, and until then it delivers to a task that is still open; a job you made yourself is never removed or redirected.

Replying in a task's thread continues the conversation the task came from. Your message runs in the session that created the task, even if that session has been compacted since, so Mesmer knows what you were talking about; the answer lands in the thread, and the original chat stays where it was. The message arrives with the task and whatever it is waiting for you to answer, and answering a repeating reminder clears that request without ending the task or its later pings. If the conversation is busy, your message waits its turn instead of interrupting, in either direction. If you have closed that conversation with `/new`, or it cannot be read, the thread gets a session of its own that starts with the last messages of the old one where they are still readable. Only you reach that conversation: other people in the thread, other bots and other profiles talk to the thread's own session, and slash commands typed there act on your session in the thread, not on the original. The exceptions are `/stop`, `/approve` and `/deny`, which act on a turn your message in that thread started.

Mesmer also tracks its own long jobs there without being asked: when its work will go on after its reply, such as a background delegation or process, it creates a working task and links the thread. The opening post says when Mesmer expects to finish and, in one line, where the work stands; both change in place, without a new message or a ping. When the finish time passes, the thread says it is running late, still without a ping. Only when another hour goes by without an update are you pinged, once per finish time, that the work may have stalled. Work that is done within the reply gets no task.

Hermes Starts is what lets the agent speak first. It creates and pins its own Discord inbox, then uses each opening message as the anchor for a new thread. Any new bot message in that channel is auto-threaded the same way — whatever path delivered it, not only `start_conversation` openings. The plugin also lets the agent ask for changes to how it runs — its instructions, access, tools, limits, or working habits — when it has actually hit friction or spotted a concrete opportunity. Inbox Sparks adds a once-per-4-hour window where the agent must weigh starting a conversation before a turn ends. The inbox is allowed to be quiet; it is not allowed to exist only as decoration.

Discord History provides read-only search over an owner-authorized PostgreSQL archive of Discord messages. It is opt-in and off by default. Papercuts keeps a structured journal of workflow friction, and its optional daily autofix cron, installed with `hermes papercuts autofix install`, turns small mechanical fixes into PRs.

Memory observability is crucial for a good agent, and stock Hermes provides almost none. Mesmer shows both reads and writes: the memory channels in your home server log edits, and memory injection is displayed in live chats. That includes the memory and user-profile blocks injected into the system prompt: a session's first turn shows their redacted content in the same tool-style card, headed `📌 Injecting saved notes`, and the card reappears only when the content changes, so steady-state turns stay quiet. The injection cards respect `display.context_injection_content`: the default keeps the redacted full-content card, `false` collapses it to its heading line alone, and multiplexed profiles plus `display.platforms.<platform>` overrides each resolve their own value. Memories recalled for the current message get their own card, headed `🧠 Injecting memory`; when the providers behind it report a discrete count, the heading is `🧠 Injecting N memories` (singular for one) instead. The saved-notes card never carries that count. Hindsight's `recall_indicator: false` suppresses only the status line, never this count. Hindsight's separate `👁️ Hindsight — recalled N memories` status line is off by default (the counted card already reports the recall); set the `recall_indicator` plugin setting to `true` to opt back in. It is display-only — the injected context still reaches the model unchanged.

The Providers category is a quota wall. Mesmer automatically monitors configured token providers for remaining usage, resets available, time till expiry, and uptime, then orders the list of preferred models to match. `quota_channels` creates Discord voice channels under a Providers category — one row each for Codex, Kimi, and Grok, and one row per Z.AI credential-pool wallet (`z.ai 1`, `z.ai 2`, …) — ordered with the same score used by fallback routing:

`quota_frac × (168h / hours_to_reset) + one full wallet per pending usage-limit reset (Codex/Grok/z.ai), all × uptime_24h × uptime_1h`

Codex and z.ai get automatic 7-day token enrichment. The channel names show what is left, when it resets, and which provider Mesmer currently prefers. The countdown carries the length of the limit it belongs to, so `39m/5h` is a five-hour limit and `4d/7d` a weekly one. The length comes from the provider's own response; when a provider does not state it, the row reads `4d left`.

`cache_trace` adds opt-in, metadata-only request tracing for cache and latency diagnosis. Enable it per profile with `hermes plugins enable cache_trace` to correlate request-component fingerprints, observed cache-field presence and API timing without storing prompt text, tool arguments or response content. Local traces are bounded and private; missing cache telemetry stays unknown rather than becoming a cache miss. See the [cache trace guide](plugins/cache_trace/README.md).

X search and Codex image generation can each pin a named proxy provider with profile-scoped credentials; an invalid pin fails closed, while leaving it unset preserves native routing. The image provider pickers recognize a valid pin as ready and skip native sign-in; a broken pin reports a setup failure. The Desktop profile editor checks X search readiness using the selected profile's own credentials.

The Codex rotation default is `gpt-6-astra` (config migration v42 advances older `gpt-5.6-sol` entries; Sol stays manually selectable). `fallback_watch` tails `agent.log` and alerts Discord when the primary model falls back; it is opt-in, off by default, and cooldown-deduped.

The Speeds category is the same trick pointed at downloads. `speed_channels` turns Discord voice channels into a download wall for qBittorrent, SABnzbd, and slskd. The names show live throughput and queue depth, and the category label shows current 1.1.1.1 ICMP latency plus the countdown to the next poll.

Adding a guest through `discord_guests` creates a private `#<guest>-<host>-lounge` under Lounges. Legacy Chat still resolves. `@everyone` stays view-denied, so only that member and the house bots can see it.

Power users will have noticed that when Mesmer is used too much, Discord rate limits it from creating new threads. Mesmer handles this automatically by queuing threads to be auto-created once the rate limit passes.

Stock Hermes is also inconsistent about when it pings you, so you end up jumping between threads checking which one needs input. Mesmer avoids pinging you on iterations or mid-run messages, but will reply to you or ping you on the final message. I found this simple change improved my productivity a lot, because I stopped burning mental bandwidth rotating between 20 chats for hours straight waiting for one to complete. There is no periodic "still working" heartbeat: Mesmer replies (or pings you) on the final message, and mid-turn signal comes from tool progress, drafts and the busy acknowledgment instead.

Gateway tool progress can use **compact** mode for one logical line per tool call — e.g. `📄 read_file({"path": "README.md", "limit": 100})` — with full JSON arguments and no preview truncation:

```yaml
display:
  tool_progress_command: true   # optional: cycle modes with /verbose
  platforms:
    discord:
      tool_progress: compact
```

Tool-progress groups always render as one fenced code box per group (not configurable); normal commentary, finals, and status notices stay standalone plain messages. On platforms that can edit messages, a grouped box shows at most one `💭 gpt-5.2 is thinking` line, always last. When that response's tool calls arrive, a blank line takes its place, so calls made together stay together. Behind a routing proxy, where you configure an alias, the line shows the model that last answered on that alias, or the alias itself the first time. If the proxy then reports a different model, the line is corrected in place.

Large tool results are paged instead of filling the context. The agent sees the first page and one line naming the next, such as `[chars 1-2,000 of 51,538. Next page: read_file(path="...", char_offset=2001)]`, and opens more only when it needs them. Nothing appears in chat unless it does. `tool_budget.preview_chars` sets the size of the first page; `tool_budget.result_size_chars` sets when paging starts and the most a later page may take. Models with a small context get shorter pages, and pages read in the same turn share that turn's limit. In a container or on a remote machine, files over 200 MB can only be read by line.

The smaller edges are handled too. Tool progress can also use **describe** mode (`tool_progress: describe`): each tool call renders as one short human phrase — and tools that accept an optional `description` argument fold that intent into the phrase, e.g. `Fetching recent Discord messages in channel 1234 to find the deploy report`. Sessions use your stable username instead of a server nickname. `DISCORD_ALLOWED_GUILDS` lets any member of a listed server talk to the bot without changing DM access. Threads rename once after the first reply lands, not halfway through a turn. Progress updates respect each platform's real message limit. Quote-replies in auto-threaded channels get their own thread by default, keeping the parent channel clean; set `discord.auto_thread_replies: false` to answer them inline instead.

Every final reply can carry a one-line runtime footer — the model the inference proxy actually served (reported via response headers, falling back to the requested alias), with the reasoning effort requested for the turn as a parenthetical shorthand, output speed, context size with its share of the window, prompt-cache share, per-turn timing breakdown, and call counts (e.g. `glm-5.4 (max) · 45t/s · 66.6k ctx (12%) · 88% cache · 16s · 1 call`) — so you can see at a glance which model actually answered, how deep it was asked to think, and where the turn's time went. Speed and cache share cover the turn's main-model requests: speed is output tokens over request time including the first-token wait, `0% cache` is a measured miss, and a figure the provider did not report is left out.

Multiplexed profiles use their own `display.show_reasoning`. When enabled, a single `💭 Reasoned about <describe>` line summarizes the first non-empty reasoning line, using Discord subtext or italic text elsewhere. Streaming previews and interim updates stay standalone, and only the completed final answer reply-pings you. If an auto-threaded root turn cannot attach a reply reference, the final message uses an inline mention instead — with a masked jump link to the message that started the thread, so you can hop straight back to it; when the guild id is unavailable it degrades to the plain mention.

Clarify prompts mention the requesting user by default; set `discord.clarify_mentions: false` to stop that. The questions are numbered plain text rather than buttons, because Discord component views time out.

Edit a Discord message you already sent and Hermes rolls the conversation back to just before it, then answers the new text. If the message was your latest, that happens straight away, stopping any reply in progress; if you have said more since, Hermes first asks you to confirm and tells you how many later messages go with it. Old replies stay in the channel, and anything the removed replies did (files changed, commands run) is not undone — the rollback note says so. A message that is still queued is simply updated. Editing your reply in a task's thread rolls back the conversation that reply continued. A message that was folded into a summary, combined with others, added to a running reply, or handled by a session its thread no longer continues cannot be rolled back to; Hermes says why and changes nothing.

The typing indicator stays on while a background delegated task is still running. MoE consult and debate progress uses one self-editing embed per call that names every configured advisor model and shows each one waiting, responded, failed, or skipped as results arrive — round by round for debates — with live N/T advisor counts on `delegate_moe_answerers`. Claude runs post a Claude-branded progress embed that links into the local viewer after the delegation tool-progress message.

## Coding delegated from chat

`delegate_agent(backend="claude")` handles medium and large jobs through the Claude Code CLI, with headless `/goal` as the default lane. Give it a `/goal <condition>` and it keeps going until a model judge, verified through the claude-glm wrapper — bundled with Mesmer and installed alongside the `hermes` command, primary glm-5.2 with a glm-5.3-flash fallback — says the condition has been met. If the goal is too long for Claude Code's 4000-character limit, Mesmer puts it in a brief inside the workdir instead of aborting the run. Claude writes stream-json output to the `claude-runs` logs while it works, so you can tail the run instead of staring at a silent chat.

Neither delegate tool has a stall watchdog or a default wall-clock limit, though a positive `timeout_seconds` still applies when you set one. `delegate_agent action='list'` shows the current tool, iteration, time since activity, and whether a child looks stalled. Slow and dead are different problems. Both delegate tools and the dev-pipeline lanes use the same agent-CLI runner underneath.

All the delegate tools (`delegate_agent` with its `subagent`/`claude` backends, the four lane tools, and `delegate_assistant`) share one lifecycle: there is no `background` parameter and no config override — the delivery mode comes from the session. On a session that can receive a late completion (interactive CLI/TUI/gateway chat) work-starts run in the background: the call returns a handle immediately and exactly one completion re-enters the conversation later. On a session that cannot (cron jobs, one-shot runs, stateless HTTP endpoints) the work runs inline and the result returns in the same call. A background dispatch refused at pool capacity fails clearly with no work started and an actionable retry instruction — an interactive work-start never silently falls back to a blocking inline run. `delegate_task` still dispatches as a hidden alias of the renamed tool.

Delegation lanes add `delegate_ui_dev`, `delegate_client_dev`, `delegate_backend_dev`, and `delegate_reverse_engineer` for focused implementation and static-analysis work. All four are always registered — each stays visible while its harness can run, and the bundled OMP default falls back to the Claude wrapper, then the in-process subagent, when the `omp` binary is missing — with `delegation.lanes` acting as a per-lane override overlay (models, soul, skills, MCP, and tool restrictions) over OMP or an existing delegation harness. Every result carries a receipt naming the lane, harness, winning model, reviewer, and verdict. See [the lane guide](skills/dev-lanes/README.md) for configuration and safety boundaries.

While a background delegation runs, the parent model automatically receives a bounded, current snapshot of its workers' observed state (accepted vs. actually started vs. active, from harness runtime evidence) with each of its own model requests — no manual status checks, log tails, or process searches needed; the one completion message still arrives on its own.

Sometimes you want the whole coding process handed off, including the paperwork. The dev-pipeline plugin takes a repo and task through MoA planning, delegated execution, mechanical verification, dual-model review, and a draft PR. It reports each stage back to chat in plain English and skips useless same-stage heartbeats. A separate claude-endurance lane uses Claude Code through claude-glm for broad or long builds.

Planning normally uses a consult; `delegate_development plan_mode=debate` runs the multi-round adversarial council instead. Reviews use a Russian-language kimi and grok pair, and `open_pr=false` skips the draft PR when you do not want one. `delegate_development` itself is currently parked and not registered.

Research has a lane of its own. `delegate_research` hands a substantial research brief to durable `researcher`-profile lanes (transient systemd user or system service) and returns one citation-checked report; every cited URL must have been fetched during the job. Set `deep_research.worker_file_tools: false` in the calling profile's config to run no-file jobs instead: lanes are pinned to `web,browser` and the synthesis writer to the empty `research_writer` toolset.

Agents are very good at ignoring the nice coding lane you built and editing the source anyway. The code-lane-gate plugin blocks in-context source edits everywhere by default, inside a git repo or not. Set `CODE_LANE_GATE_E2E=0` to opt out. Terminal writes are still a known v1 bypass.

One model is usually enough. When it is not, `delegate_moe_answerers` and `delegate_moe_debaters` give you Mixture-of-Experts consults and debates without leaving the chat. Both tools were restored from the archive. Reference advisors do not enter configured or automatic fallback chains when their client is missing or request recovery fails; those failures stay attached to the selected advisor. Provider-specific same-client recovery remains unchanged, including Nous catalog self-healing.

`claude_viewer` ships the Claude run viewer with Mesmer and installs and starts it automatically on Linux/systemd when the gateway comes up. The "Watch live session" link in a `delegate_agent(backend="claude")` embed uses this machine's LAN or Tailscale address, detected at runtime, instead of somebody else's hardcoded IP, so it works on any install. Use `hermes claude_viewer status|enable|disable|reconcile` to control it. Opening a run lands on its original prompt, with `G` jumping to the live tail. The viewer has no authentication, so keep it on your LAN or tailnet. If the port is already being served by a viewer you started yourself, reconcile stands down instead of starting a small civil war over one socket.

`mission_control` points the same local-viewer idea at every session, not just Claude runs: `hermes mission_control serve` puts a messenger-style web inbox for the last 24 hours of Mesmer on loopback, across the main database and every profile. The top **Your turn** section collects pending Clarify prompts and idle open conversations whose latest message is an assistant answer. Working sessions without pending input remain Active; closed conversations stay excluded. Sections stay honest (Your turn, Active, Open · unfinished, Open · completed, Closed) and open sessions always render ahead of closed ones, however much newer the closed session's last activity is; closed means the projected tip carries `ended_at` or the archived flag, so an ended-but-unarchived conversation never sits in an open section. Transcripts render with maximal runs of consecutive tool calls collapsed into expandable groups, pages poll live, and a composer starts new chats or replies by admitting an authenticated, profile-scoped run on the core API server (`/v1/runs`) so no child process is ever spawned and the prompt never leaves the one request's JSON body — a send the API refuses (busy, unreachable, session mismatch) fails explicitly with the text restored for retry; when a run asks a clarifying question the card pauses it, blocks the composer, and the answer is proxied back through the same profile-scoped session clarify routes (`GET`/`POST /api/sessions/{session_id}/clarify`) with that profile's own key to resume it, with stale, cross-session, or ambiguous answers refused. Codex's between-tools commentary renders as ordinary messages — recovered only from the narration column, never tool arguments — and dispatched research jobs land under their parent's sub-agents section instead of posing as separate top-level chats. Participants render as generic letter badges, optionally layered with local avatar PNGs you drop beside a profile's database (a missing or broken image just falls back to the letter). It reads through bounded SQL so a giant tool blob never leaves the database whole, is stdlib-only with no external assets, and adds no model tools. Like the Claude viewer it has no authentication: loopback is the supported bind, a non-loopback `--host` is explicit and warned about at startup, and remote access is your authenticating proxy's problem. The optional `mission_control` config section holds `host`, `port`, and `discord_sync`; the Discord archive mirror runs only when a `DISCORD_BOT_TOKEN` sits in the `.env` beside a profile's database.

## Matrix inbox conversations

Matrix rooms can opt into one-private-room-per-message routing with `matrix.inbox_rooms`. Each authorized new top-level text or media message creates an ordinary invite-only private room—not an `m.direct` direct message—invites the sender, carries the original event into that room's session, and keeps the answer and follow-ups there instead of creating a synthetic thread. The inbox gets a child-room link, while the child links back to the opening event. Existing sender and room allowlists still apply; edits, replies, commands, notices, bots, and unauthorized senders do not create rooms.

```yaml
matrix:
  inbox_rooms:
    "!inbox:matrix.example.org": null
    "!requests:matrix.example.org": "!optional-space:matrix.example.org"
```

Encrypted openings preserve encryption in the child or fail closed. Replay/restart recovery uses profile-scoped metadata and bot-owned Matrix account data without storing opening text. Parent-space linking is optional and permission-aware. See the [Matrix guide](website/docs/user-guide/messaging/matrix.md#inbox-rooms-one-private-room-per-opening-message) for permissions, excluded events, and failure behavior.

## Memory and profiles

Memory should fail loudly. Memory-provider tools return dead API keys, 401s, and timeouts as real errors instead of pretending there was simply nothing to store or recall.

Hindsight can use `{chat}` inside `bank_id_template`, which gives one profile a separate bank for each messaging chat. It also skips memory lines already injected earlier in the same session. On the first bank init, Mesmer seeds a `retain_mission` that ignores transient task state and two recall rules: prefer newer facts and ignore session dumps.

Hermes IDE is now Mesmer, and old installs remember the old name. After updating, each existing profile gets one agent run, started by the gateway that serves it, that corrects the product name and repository address in its `MEMORY.md`, `USER.md`, `SOUL.md`, own skills, and external memory provider. The run uses that profile's own model and credentials. Before it starts, Mesmer copies the local files to `backups/mesmer_rename/` in the profile's home. The report goes to the profile's `/setnotify` channel, or stays in `cron/output/` if it has none. A failed run is tried at most three times. New profiles never get one. To prevent it, set `memory.rename_update: false` in `config.yaml` before the update, or delete the "Mesmer rename" cron job before it runs.

The default SOUL gives fresh profiles a credential preflight before asking you for another key. They check environment variables, `.env`, local secret files, and any configured secret manager first. Asking the human again is the last step, where it belongs.

Research and sandbox profiles often need to read files without being allowed to rewrite the machine. `hermes profile create NAME --read-only` creates a profile with the `file_readonly` toolset: `read_file` and `search_files`, without `write_file` or `patch`. On an existing profile, `hermes tools enable file_readonly` swaps out the normal `file` toolset the same way on every platform.

## WhatsApp missions

WhatsApp chats can be given a job instead of being left as permanent open conversations. Assistant chats expose the mission-aware `end_session` tool or the one-way `escalate_task` tool.

Goal-bound missions use the missions plugin through `delegate_assistant` and `end_session`. Mission-only DMs are controlled by `platforms.<whatsapp|whatsapp_cloud>.extra.mission_only_dms` and are off by default. When enabled, Mesmer answers those DMs only while an assistant mission is attached to the chat.

A mission on a `@g.us` group admits exactly that group. It needs no mention and keeps all members in one shared session. Profile-scoped pairing no longer leaks into the global allowlist.

Allowlisted groups can also observe unmentioned chatter with `observe_unmentioned_group_messages` and `require_mention`. This is off by default. Mesmer stores the chatter as context but waits until the next ping or mention before replying.

## Operations

A stalled gateway should not look dead. `display.retry_progress` adds a live provider retry and fallback bubble during stalls; it is off by default. Replies can also end with a timing split for total, API, tools, and other time, which is off by default upstream. Tool previews are capped at `display.tool_preview_length`; 0 (the Discord default) shows the full command and all arguments.

A gate that fails its config check fails safe and now says so. An invalid `response_gate` or `reaction_gate` block keeps the platform loading with that gate off, and the validation error surfaces in `hermes gateway status`, `/api/status`, and the dashboard's Channels page instead of only the log — so a gate that never runs cannot masquerade as a gate that was never configured. The notice clears only after an accepted effective change (the gate corrected or disabled at boot, reconcile, or live reload) or once the profile is removed; a rejected reload keeps the previous gate running, so its notice stays.

Important status and warning notices a platform outage swallowed are not lost either: when the transport marks a notice send as a transient failure, the delivery ledger retains it, and the same reconnect that revives the adapter replays it into the original chat (thread included, prefixed with a ♻️ recovered-notice marker, no pings). Notices already delivered never replay.

Steered follow-ups get a second "✅ Steer delivered" acknowledgement when the text actually reaches the model's context. Accepted and delivered are different states, although software often enjoys pretending otherwise.

`/restart` waits for active sessions to finish naturally — with no cap, so a user-requested restart never interrupts in-flight work, however long the last session takes. New work is refused while it waits, and the restart proceeds only once every active session, cron run, API run, and owned background delegation has finished. A delegation the gateway is still running counts like any other in-flight turn: the restart holds while the child runs, and it keeps holding while the finished result is queued for its chat or mid-delivery — but only for a bounded window, so an undeliverable completion can never pin the process forever: one result holds a restart for at most 300 seconds counted from its publication, or from its first acceptance if it was restored after a start, and handing it back and accepting it again resumes that clock. An expired hold simply stops blocking, the durable row stays pending, and a running gateway delivers the result instead of losing it. Delegation records driven from outside the process — a mission waiting on a human, a foreground inline wait — never block the restart. `agent.restart_after_turn_timeout` is legacy and ignored for this wait. Before the restart is queued, both `/restart` and the `restart` tool run a short read-only source check of the installed checkout — root-level Python files, Python under `agent/`, `cron/`, `gateway/`, `hermes_cli/`, `plugins/`, and `tools/`, plus `plugin.yaml` files under `plugins/` — and warn the requester in the same chat when uncommitted runtime source changes exist in that scope (or, honestly, when the check cannot finish); the warning is informational only — it never asks for confirmation, never blocks recovery and adds at most four seconds before queuing, is skipped for packaged installs, and `drift_watch` remains the separate periodic record. Plain user messages that arrive during the wait follow the busy-input policy: with `queue` or `steer` they are appended to a durable on-disk snapshot and replayed when the gateway comes back, starting the session's turn so the message can be answered after recovery (each claim remains durable until its message finishes successfully; queued, refusal, and shutdown notices never count as answers). Replay is at-least-once: a crash between an external effect and recording completion can repeat that effect — and records for a platform still offline at boot wait on disk until it reconnects, as does the whole queue if a retry write fails until storage recovers. Each queued record also carries a lifecycle stamp of the draining process, so a replayed turn in the successor process tells the model — once, on that turn — that the restart completed and this message was queued during it; a same-process replay or a record without proof claims nothing, and the queued message is delivered either way. With the default `interrupt` posture, or during an external quiesce with no restart requested, they get the honest drain notice instead, on the idle and busy paths alike. Busy sessions that were already promised "queued for the next turn" get the same durability. Slash commands outside the lifecycle/read-only allowlist still get the drain notice instead of being queued. On Discord the requester gets one ⏸️ embed in the same chat, and only their reaction asks the other live chats to park safely now; that reaction-time snapshot is the only set resumed after restart. The shutdown warning shows each accepted LLM park steer. Chats that received the warning get a matching ♻️ back-online notice after the gateway returns, including after a raw SIGTERM.

A background result counts as delivered only once an agent run has received its text (for an API session, once it is stored in the transcript), or the successor has confirmed taking it. If that turn is stopped, refused, cancelled, or fails first, the result goes back to its row, and any running gateway that serves its profile takes it from there within seconds, without another restart: the same gateway again, or a successor that had already started. That includes results of served profiles and results left by a process that died; one that a live CLI on the same ledger still has queued is never taken from it. The exception is a result whose source names no profile, such as one from a `default` chat known only by its session key or from a raw API session: only a gateway launched as that profile takes it, and where the profile is merely served as a secondary it stays pending. A result still waiting when the chat resets after idling or overnight runs in the chat's new session, while `/new` and `/resume` discard it with the conversation that asked for it. A result the session cap keeps refusing is retried with growing pauses of up to 30 seconds, without a notice in the chat and without using up its delivery attempts. A result that arrives during a live turn waits for its own turn and never answers a question meant for the user.

A session the bounce kills mid-turn — drain timeout, crash, anything it did not agree to — resumes transparently instead of being told the gateway restarted. Mesmer re-runs that turn's still-unanswered calls literally through the normal dispatcher — same name, call id, and arguments, side-effecting calls included — keeps every completed result, and continues the turn through the same continue-after-tool-results path an uninterrupted loop uses. Nothing synthetic is added anywhere: no restart note, no continuation note, no recovery user row in the model request or the transcript. If real user text arrives while recovery closes the batch, it runs verbatim as the next message after the batch completes. Only sessions that accepted the park steer see restart guidance. The one call never replayed is the lifecycle request that caused the bounce (the `restart` tool or a shell command targeting the gateway itself): it keeps the existing UNKNOWN effect-disposition treatment so a bounce cannot re-trigger itself, and calls that cannot pair unambiguously (duplicate or missing call ids) fail closed the same way instead of guessing.

Discord recovery keeps the original message identity across interrupted-turn resume, missed-message backfill, and startup queue drain. A message already being recovered or answered is not dispatched again by those replay paths; failed work stays retryable, and background completion notices do not count as answers to earlier human messages.

An edited Discord message counts as unanswered until its new text gets a reply, so if the gateway dies or the rerun breaks off before then, missed-message backfill runs the new text. Messages that an edit or `/undo` removed are not run again.

Agents can call the `restart` tool as well. It queues immediately through the same drain path as `/restart`, including when other sessions or background jobs are active. The drain refuses new work and waits for every in-flight turn to finish naturally before the gateway bounces and sends the requesting chat its comeback notice. Restart lifecycle notices provide the user-facing status, without a second progress bubble sitting beside them. An opt-in hub bounce is available on both surfaces — `/restart --hub` or `restart_hub: true` on the tool: the successor gateway process restarts `hermes-discord-hub.service` after it comes up (never the dying process); if the unit or systemctl is missing, the restart reports a warning and continues rather than failing. The tool's socket transport verifies the answerer against the session's serving stamp: it proceeds when the answerer is that process, attests it as a hub-ready successor, or is the newest generation of the conversation's own array (proven by the hub's generation registry — a restart asked from an older draining generation forwards to the newest, the array design); anything unprovable is a refusal naming both pids with a truthful per-role reason, and the ack it renders names the process that will actually restart, never a dying forwarder. Updates replace the shared Discord process as well: the first gateway that starts on the new code restarts one still running the old code, once, which briefly reconnects Discord.

Restart handoffs no longer hide the serving process: a gateway turn carries a concise runtime note naming the pid that actually serves it (a successor is credited only on hub-attested readiness), and when the serving process changes mid-conversation the first turn after the handoff adds a transition note — the old process's pid and start fingerprint, what carried over (persisted history and task context stay valid) and what did not (terminal sessions, background processes, kernels, sockets, caches, tool handles: revalidate before reuse) — so a handoff never reads as a new task. When the handoff also crosses a BUILD change, a third note rides: the code delta between the two builds — `git log --oneline` commit subjects and the `git diff --stat` (head+tail capped at ~4000 chars with an explicit truncation marker), plus a one-line pointer that the full diff is available via terminal — on its own Discord injection card ("📝 Injecting code delta"). The delta is never fabricated: an unrecorded/unreadable predecessor build (a pre-feature record) or a failing git renders a short "could not be computed" note naming the reason instead, and an unreadable current build (pip installs without git) stays silent rather than emitting a card it could never settle. A durable per-session `served_by` record makes the predecessor knowable even on the successor's first turn, and durably remembers the exact runtime note the session already saw — a byte-identical repeat of that note is suppressed, so an ordinary same-process turn pays no note, while any real change (process handoff, drain beginning, the hub readiness ack) still rides. The record also carries the build sha the previous turns ran: like the note proof, the sha proof is ack-gated (staging keeps the predecessor's sha and only the api_content sidecar stamp settles it), so a turn that crashes before its stamp re-emits the delta next turn, and the delta never shells out to git more than once per build pair. Only the main profile gets these three notes: a turn under a named profile gets none and leaves its `served_by` record untouched, and its restart-resume message keeps the guidance on what to do next but does not name the serving process. `hermes gateway status` prints a "Serving gateway identity" block that is green only for a proven serving role: an answerer without restart-handoff state (a legacy build) is never green — alone it is "unknown", beside a second live gateway process it is "ambiguous" — and a chained-restart marker from a dead process generation is reported as stale ("will not run"), never as queued. The `restart` tool queues onto the control socket only through an owner proven for this conversation (the serving process itself, a hub-ready attestation of it, or the registry-proven newest generation of its array) and rewrites an overlap ack to name the process that will actually restart. The whole contract ships twice — the Python implementation and a Go twin (`internal/servingidentity`) — pinned case-for-case against one shared JSON honesty table.

Lifecycle messages can go to a dedicated channel per platform with `/setnotify` and `/clearnotify`, which keeps startup and shutdown noise out of the home chat. The system prompt also tells the agent its own platform display name; on Discord that means the server nickname or global name appears as `**Your name:**` in session context.

`auto_update` runs unattended Mesmer updates through an independent Linux/systemd timer, controlled with `hermes auto_update status|enable|disable|reconcile`. The default schedule is four times a day (00:00, 06:00, 12:00, 18:00), with no randomized delay. Every tick prepares the available update even while Mesmer is busy, and the fleet restarts onto a fully prepared update only once Mesmer is idle, ignoring stale streaming or unanswered rows outside the idle window. Before each update, quick snapshots keep the newest three plus the smallest set of older snapshots still holding the only usable (integrity-verified) copy of a database the newer ones skipped or failed to capture — retention is recovery-aware, so a database too large for the per-file cap never loses its last good copy to pruning. Note the limitation: capped updates preserve older copies, they do not create a fresh copy of an oversized database; capture one with a manual snapshot or full backup.

`drift_watch` keeps a default-on eye on the live checkout. Twice an hour it inventories uncommitted drift, and when the drift set changes it captures a patch and copies untracked files, using auditd attribution where available. `hermes drift_watch reconcile` repairs its timer and setup. It watches and records; it is read-only toward git state.

Cron jobs do not get to casually restart the gateway or rewrite the live checkout. A quote-aware lifecycle guard blocks cron-spawned commands that try either one. Narrowly recognized Python read-and-print observations can inspect lifecycle phrases as data. Command-visible redirection, shell state, expansions, and ambiguous pipeline consumers keep the original text visible to the guard. This lexical check does not validate ambient interpreter, import-path, or executable lookup state.

A cron job can claim its own scrollback with a `thread:` deliver token: `deliver: thread:<chat id>` (or `thread:<platform>:<chat id>` when the platform must be explicit) opens a fresh thread named after the job on first delivery. The concrete `platform:chat:thread` target is written back onto the job, so later runs — and restart-safe worker replays, which cannot create threads — reuse it instead of minting duplicates. When no live thread-capable adapter is available, the run still delivers flat on the parent chat and the job is left untouched. Failure notices on the `failure_deliver` lane never create threads.

Installs with a provisioned inbox channel (hermes_starts, or the home_server `#inbox`) get that behavior by default: a job created from a Discord session in the inbox's guild whose delivery would default to `origin` is rewritten at create time to the `inbox` token, giving every cron job its own job-named thread under the inbox instead of rooting in the chat it was created from. Explicit targets are never rewritten, installs without a provisioned inbox are unaffected, and `cron.inbox_delivery_enforce: false` opts out.

Config gains API retry backoff timing plus fallback chains for web search and web extract. `agent.tool_call_narration_guidance` is on by default and asks the model to briefly explain a tool call before it makes one. Parent agents run on a default 512-turn budget (`agent.max_turns`, the same default `run_agent.py`'s `main()` uses); set it higher or to `none`/`0` for no limit. The silent default — what a no-override install lands on when `model.default` is empty and no model was ever picked — is Grok-4.6 through xAI OAuth (`xai-oauth`), matching the reference gateway's primary; every implicit path shares one source of truth (`PREFERRED_SILENT_DEFAULT_PROVIDER`/`_MODEL` in `hermes_cli/models.py`, mirrored by the model catalog's `default` labels, with aggregators spelling it `x-ai/grok-4.6`). The GLM-5.3-Flash / GPT-5.6-Sol / Kimi-K3 fallback chain is unchanged. `security.allow_agent_config_writes` lets an operator opt out of the `write_file` and `patch` guard on the Mesmer config file; it is off by default. `display.notify_on_complete` can send a native OS notification when a turn finishes, including over an SSH target, and is also off by default.

`compression.tail_mode` defaults to `lean`, which clamps the verbatim tail to 10–25K. Set it to `legacy` to restore the old `0.20 × threshold` tail.

`compression.trim_after_cache_expiry` (on by default) makes a chat cheaper to resume after a break. When more time than the prompt cache lifetime has passed since the last message, the provider charges for the whole prompt again. Before the first request of that turn, tool results over 4,000 characters are replaced with short notes, once, if that saves at least about 2,000 tokens. Each note names the tool, the original size and the `session_search` call that returns the full text. Failed results, your answers to the agent's questions, the newest 8 messages and skills still in use stay whole. The chat history you see keeps the full results. If any earlier message is recent, or the time of the last reply is unknown, nothing changes. It needs `compression.enabled`, the `session_search` tool and prompt caching that is not switched off, and does nothing for chats the Codex app-server runs, because that server keeps its own history. Turning it off stops new trims; existing notes stay.

The cache lifetime depends on the route the chat is using at that moment. Where Hermes adds cache markers to its requests (Claude, for example), it is `prompt_caching.cache_ttl`: 5 minutes or 1 hour. Elsewhere the provider or a proxy may cache by itself, and Hermes cannot see for how long, so it is `prompt_caching.automatic_cache_lifetime_seconds`. The default, 3600, is deliberately long. Set it lower if you know your provider forgets sooner: too low a value trims prompts that are still cached, and they are then charged in full.

On Discord, automatic context compression reports as a single tool-style status instead of scattered notices: one `🗜️ context_compress · …` message appears when an attempt starts (`selecting compressor` until the provider route is actually chosen, then edited to name it while the summary runs) and is edited in place when the attempt resolves — `✅` with the real provider/model and before/after message counts only when compression genuinely commits (a deterministic local summary is labelled as such, never credited to a provider), or a short failure category (e.g. `summary provider timed out`) with a `/compress` retry hint when it does not. A cooldown warning after a failed attempt folds into the same message rather than posting again. The gateway's pre-agent session-hygiene pass gets the same card: it posts when the summary work starts, and when the turn-hold budget releases your message while the summary is still streaming, the card switches once to "still compressing in the background" and later resolves to `✅` at the fenced adoption boundary (or `⚠️` if nothing commits) — replacing the separate deferral/timeout notices it used to post. Other platforms see no card at all and keep their existing notices.

## Inherited upstream documentation

The material below is retained from [NousResearch/hermes-agent](https://github.com/NousResearch/hermes-agent) as a historical reference, not a promise of feature or configuration parity. Its installation commands target Nous Hermes, not Mesmer. Use this repository's documentation and [issue tracker](https://github.com/QuixThe2nd/mesmer/issues) for fork-specific behaviour and support.

---

<p align="center">
  <a href="https://hermes-agent.nousresearch.com/">Hermes Agent</a> | <a href="https://hermes-agent.nousresearch.com/">Hermes Desktop</a>
</p>
<p align="center">
  <a href="https://hermes-agent.nousresearch.com/docs/"><img src="https://img.shields.io/badge/Docs-hermes--agent.nousresearch.com-FFD700?style=for-the-badge" alt="Documentation"></a>
  <a href="https://discord.gg/NousResearch"><img src="https://img.shields.io/badge/Discord-5865F2?style=for-the-badge&logo=discord&logoColor=white" alt="Discord"></a>
  <a href="https://github.com/NousResearch/hermes-agent/blob/main/LICENSE"><img src="https://img.shields.io/badge/License-MIT-green?style=for-the-badge" alt="License: MIT"></a>
  <a href="https://nousresearch.com"><img src="https://img.shields.io/badge/Built%20by-Nous%20Research-blueviolet?style=for-the-badge" alt="Built by Nous Research"></a>
  <a href="README.zh-CN.md"><img src="https://img.shields.io/badge/Lang-中文-red?style=for-the-badge" alt="中文"></a>
  <a href="README.ur-pk.md"><img src="https://img.shields.io/badge/Lang-اردو-green?style=for-the-badge" alt="اردو"></a>
  <a href="README.es.md"><img src="https://img.shields.io/badge/Lang-Español-orange?style=for-the-badge" alt="Español"></a>
</p>

**The self-improving AI agent built by [Nous Research](https://nousresearch.com).** It's the only agent with a built-in learning loop — it creates skills from experience, improves them during use, nudges itself to persist knowledge, searches its own past conversations, and builds a deepening model of who you are across sessions. Run it on a $5 VPS, a GPU cluster, or serverless infrastructure that costs nearly nothing when idle. It's not tied to your laptop — talk to it from Discord while it works on a cloud VM.

Use any model you want — OpenRouter, OpenAI, your own endpoint, and [many others](https://hermes-agent.nousresearch.com/docs/integrations/providers). Switch with `hermes model` — no code changes, no lock-in.

<table>
<tr><td><b>A real terminal interface</b></td><td>Full TUI with multiline editing, slash-command autocomplete, conversation history, interrupt-and-redirect, and streaming tool output.</td></tr>
<tr><td><b>Lives where you do</b></td><td>Discord, Slack, WhatsApp, Signal, and CLI — all from a single gateway process. Cross-platform conversation continuity.</td></tr>
<tr><td><b>A closed learning loop</b></td><td>Agent-curated memory with periodic nudges. Autonomous skill creation after complex tasks. Skills self-improve during use. FTS5 session search with LLM summarization for cross-session recall. Compatible with the <a href="https://agentskills.io">agentskills.io</a> open standard.</td></tr>
<tr><td><b>Scheduled automations</b></td><td>Built-in cron scheduler with delivery to any platform. Daily reports, nightly backups, weekly audits — all in natural language, running unattended.</td></tr>
<tr><td><b>Delegates and parallelizes</b></td><td>Spawn isolated subagents for parallel workstreams. Write Python scripts that call tools via RPC, collapsing multi-step pipelines into zero-context-cost turns.</td></tr>
<tr><td><b>Runs anywhere, not just your laptop</b></td><td>Seven terminal backends — local, Docker, SSH, Singularity, Modal, Daytona, and Vercel Sandbox. Daytona and Modal offer serverless persistence — your agent's environment hibernates when idle and wakes on demand, costing nearly nothing between sessions. Run it on a $5 VPS or a GPU cluster.</td></tr>
<tr><td><b>Research-ready</b></td><td>Batch trajectory generation, trajectory compression for training the next generation of tool-calling models.</td></tr>
</table>

---

## Quick Install

### Linux, macOS, WSL2, Termux

```bash
curl -fsSL https://hermes-agent.nousresearch.com/install.sh | bash
```

> **Android / Termux:** The tested manual path is documented in the [Termux guide](https://hermes-agent.nousresearch.com/docs/getting-started/termux). On Termux, Hermes installs a curated `.[termux]` extra because the full `.[all]` extra currently pulls Android-incompatible dependencies.

After installation:

```bash
source ~/.bashrc    # reload shell (or: source ~/.zshrc)
hermes              # start chatting!
```

---

## Getting Started

```bash
hermes              # Interactive CLI — start a conversation
hermes model        # Choose your LLM provider and model
hermes tools        # Configure which tools are enabled
hermes config set   # Set individual config values
hermes config get   # Print individual config values
hermes gateway      # Start the messaging gateway (Discord, Slack, etc.)
hermes setup        # Run the full setup wizard (configures everything at once)
hermes update       # Update to the latest version
hermes doctor       # Diagnose any issues
```

📖 **[Full documentation →](https://hermes-agent.nousresearch.com/docs/)**

---

## CLI vs Messaging Quick Reference

Hermes has two entry points: start the terminal UI with `hermes`, or run the gateway and talk to it from Discord, Slack, WhatsApp, Signal, or Email. Once you're in a conversation, many slash commands are shared across both interfaces.

| Action                         | CLI                                           | Messaging platforms                                                              |
| ------------------------------ | --------------------------------------------- | -------------------------------------------------------------------------------- |
| Start chatting                 | `hermes`                                      | Run `hermes gateway setup` + `hermes gateway start`, then send the bot a message |
| Start fresh conversation       | `/new` or `/reset`                            | `/new` or `/reset`                                                               |
| Change model                   | `/model [provider:model]`                     | `/model [provider:model]`                                                        |
| Set a personality              | `/personality [name]`                         | `/personality [name]`                                                            |
| Retry or undo the last turn    | `/retry`, `/undo`                             | `/retry`, `/undo`                                                                |
| Compress context / check usage | `/compress`, `/insights [--days N]`            | `/compress`, `/insights [days]`                                                 |
| Browse skills                  | `/skills` or `/<skill-name>`                  | `/<skill-name>`                                                                  |
| Interrupt current work         | `Ctrl+C` or send a new message                | `/stop` or send a new message                                                    |
| Platform-specific status       | `/platforms`                                  | `/status`, `/platform`                                                           |

For the full command lists, see the [CLI guide](https://hermes-agent.nousresearch.com/docs/user-guide/cli) and the [Messaging Gateway guide](https://hermes-agent.nousresearch.com/docs/user-guide/messaging).

---

## Documentation

All documentation lives at **[hermes-agent.nousresearch.com/docs](https://hermes-agent.nousresearch.com/docs/)**:

| Section                                                                                             | What's Covered                                             |
| --------------------------------------------------------------------------------------------------- | ---------------------------------------------------------- |
| [Quickstart](https://hermes-agent.nousresearch.com/docs/getting-started/quickstart)                 | Install → setup → first conversation in 2 minutes          |
| [CLI Usage](https://hermes-agent.nousresearch.com/docs/user-guide/cli)                              | Commands, keybindings, personalities, sessions             |
| [Configuration](https://hermes-agent.nousresearch.com/docs/user-guide/configuration)                | Config file, providers, models, all options                |
| [Messaging Gateway](https://hermes-agent.nousresearch.com/docs/user-guide/messaging)                | Discord, Slack, WhatsApp, Signal, Home Assistant |
| [Security](https://hermes-agent.nousresearch.com/docs/user-guide/security)                          | Command approval, DM pairing, container isolation          |
| [Tools & Toolsets](https://hermes-agent.nousresearch.com/docs/user-guide/features/tools)            | 40+ tools, toolset system, terminal backends               |
| [Skills System](https://hermes-agent.nousresearch.com/docs/user-guide/features/skills)              | Procedural memory, Skills Hub, creating skills             |
| [Memory](https://hermes-agent.nousresearch.com/docs/user-guide/features/memory)                     | Persistent memory, user profiles, best practices           |
| [MCP Integration](https://hermes-agent.nousresearch.com/docs/user-guide/features/mcp)               | Connect any MCP server for extended capabilities           |
| [Cron Scheduling](https://hermes-agent.nousresearch.com/docs/user-guide/features/cron)              | Scheduled tasks with platform delivery                     |
| [Context Files](https://hermes-agent.nousresearch.com/docs/user-guide/features/context-files)       | Project context that shapes every conversation             |
| [Architecture](https://hermes-agent.nousresearch.com/docs/developer-guide/architecture)             | Project structure, agent loop, key classes                 |
| [Contributing](https://hermes-agent.nousresearch.com/docs/developer-guide/contributing)             | Development setup, PR process, code style                  |
| [CLI Reference](https://hermes-agent.nousresearch.com/docs/reference/cli-commands)                  | All commands and flags                                     |
| [Environment Variables](https://hermes-agent.nousresearch.com/docs/reference/environment-variables) | Complete env var reference                                 |

## Contributing

We welcome contributions! See the [Contributing Guide](https://hermes-agent.nousresearch.com/docs/developer-guide/contributing) for development setup, code style, and PR process.

Quick start for contributors — use the standard installer, then work from the
full git checkout it creates at `$HERMES_HOME/hermes-agent` (usually
`~/.hermes/hermes-agent`). This matches the layout used by `hermes update`, the
managed venv, lazy dependencies, gateway, and docs tooling.

```bash
curl -fsSL https://hermes-agent.nousresearch.com/install.sh | bash
cd "${HERMES_HOME:-$HOME/.hermes}/hermes-agent"
uv pip install -e ".[all,dev]"
scripts/run_tests.sh
```

Manual clone fallback (for throwaway clones/CI where you intentionally do not
want the managed install layout):

Create the venv outside the cloned source tree — a venv inside the directory
the agent operates from can be wiped by a relative-path command the agent runs
against its own checkout, destroying the running runtime mid-session.

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
uv venv ~/.hermes/venvs/hermes-dev --python 3.11
source ~/.hermes/venvs/hermes-dev/bin/activate
uv pip install -e ".[all,dev]"
scripts/run_tests.sh
```

---

## Community

- 💬 [Discord](https://discord.gg/NousResearch)
- 📚 [Skills Hub](https://agentskills.io)
- 🐛 [Issues](https://github.com/NousResearch/hermes-agent/issues)
- 🔌 [computer-use-linux](https://github.com/avifenesh/computer-use-linux) — Linux desktop-control MCP server for Hermes and other MCP hosts, with AT-SPI accessibility trees, Wayland/X11 input, screenshots, and compositor window targeting.

---

## License

MIT — see [LICENSE](LICENSE).

Built by [Nous Research](https://nousresearch.com).
