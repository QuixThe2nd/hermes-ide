# gateway/ — messaging gateway, adapters, delivery

Applies on top of the root `AGENTS.md`.
New platform adapter: follow `gateway/platforms/ADDING_A_PLATFORM.md` step by step.

## Shape
<!-- guide: core -->

`gateway/run.py` is the facade; phases live in `run_*.py` (startup, adapters, inbound, turn, busy,
goals, notifications, shutdown, ...), sessions in `session*.py`, slash handlers in
`slash_commands_*.py` mixins, authorization in `authz_mixin.py`, adapters in `platforms/<name>.py`
over `platforms/base.py`. `builtin_hooks/` is the extension point for always-registered gateway
hooks (none shipped). The gateway reads user YAML **raw** (`run.py` + `config.py`), not through
`DEFAULT_CONFIG` — a key the CLI sees but the gateway doesn't means you're on the wrong loader
(`hermes_cli/AGENTS.md`). Each adapter picks a base toolset (WhatsApp → `"hermes-whatsapp"`).

Slash commands: handlers are looked up by name through `_command_handler_table`; a command is
listed in `_IDLE_COMMANDS` or `_PLAIN_COMMANDS` (works mid-run) in `run_busy.py`. No
`if canonical == ...` chains. Registry + adding a command: `hermes_cli/AGENTS.md`.

## Tool-progress defaults
<!-- guide: paths=display_config.py,*progress*.py,stream_*.py,run_turn*.py -->

Resolved by `display_config.py` (`_GLOBAL_DEFAULTS` + tiers): `tool_progress` defaults to `describe`
and `tool_progress: all` (or a bare `true`) is the explicit verbose opt-in. Tool-progress rows ALWAYS
render in fenced code boxes (enforced in code, not configurable). Boxing covers every lane —
accumulated bubbles, `separate` per-row messages and non-editable sends (`format_progress_group` /
`format_progress_row`); a row carrying its own 3+ fence ships unboxed. Pass rows RAW to these
helpers — never pre-boxed — so nothing double-boxes.

## The gateway has TWO message guards — both must bypass interactive/control replies
<!-- guide: core -->

While an agent is running, an inbound message passes two sequential guards: (1) the **base
adapter** (`platforms/base.py`) queues it in `_pending_messages` when `session_key in
self._active_sessions`; (2) the **runner** (`run.py`/`run_busy.py`) intercepts `/stop`, `/new`,
`/queue`, `/status` and replies to pending clarify/slash/MCP prompts before they reach
`running_agent.interrupt()`. Any new command or prompt reply that must reach the runner while the
agent is blocked MUST bypass BOTH guards and be dispatched inline — never via
`_process_message_background()`, which races session lifecycle.

## Streaming delivery contract (stream-is-the-message adapters)
<!-- guide: paths=stream_*.py,delivery*.py,platforms/*,relay/*,run.py,run_turn*.py,run_busy.py,run_goals.py,run_notifications.py,restart_preflight.py -->

Adapters with `draft_stream_is_message = True` (relay Slack native streaming) keep ONE cumulative
native stream per turn; the stream IS the final message. Four invariants, each from a live
duplicate-final incident (NS-658 canary ledger, hermes#85796 / gateway-gateway#210); violating any
re-creates a duplicate or frozen stream:

1. **Draft frames are prefix-stable.** Frame N must be a string prefix of frame N+1. Never mutate
   drafts per tick — no fence-closing (`ensure_closed_code_fences`), cursor suffix, segment-state
   resets at tool boundaries, or mrkdwn conversion. A non-prefix frame forces a whole-snapshot
   re-append ("stacked copies"). The finalize path may still transform the real final.
2. **The consumer declares the final; the adapter never guesses.** `finish(final_text)` carries the
   completed `final_response` (verifier footer, completion explainer included). New post-stream
   augmentation MUST ride this payload — mutating `final_response` after the seal re-opens the
   `delivered_final_matches` mismatch → corrective duplicate send.
3. **Interim sends carry `metadata["_interim_send"] = True`.** Any consumer-side `adapter.send()`
   that is not the turn-final (commentary, segment-tail flushes) must set it or seal-interception
   seals the live stream with interim text. Seal-interception exists at BOTH egress doors (`send()`
   and `send_for_platform()`); a new egress door needs the same two checks.
4. **Reconcile by edit, never by plain send.** A lane delivering a final beside a sealed stream
   (queued follow-ups, media-accompanied finals) first tries `edit_message` on the consumer's
   `message_id`; plain `send()` only when no editable message exists. A sealed native stream is a
   regular message — `chat.update` works (live-verified).

Contract tests: `tests/gateway/test_stream_final_contract.py` (mutation-checked). Slack ground
truth: `chat.*Stream` speaks STANDARD markdown, not mrkdwn; `stopStream.markdown_text` APPENDS;
`startStream`/`stopStream` are Tier 2 (~20/min). Check `draft_stream_is_message is True` —
MagicMock adapters in older tests auto-create truthy attributes.

## Background process notifications
<!-- guide: paths=*notif*.py,completion_settlement.py,run_turn_runner.py -->

`terminal(background=true, notify_on_complete=true)` starts a gateway watcher that detects
completion and triggers a new agent turn. Verbosity: `display.background_process_notifications`
(or `HERMES_BACKGROUND_NOTIFICATIONS`): `concise` (default; one line, failures append an output
tail), `all` (running updates + final raw output), `result` (final raw output only), `error`
(final raw output only on non-zero exit), `off`.

The watcher is armed on the gateway loop at registration time (`terminal_tool_background.py::
_register_completion_watcher` → `run_notifications.py::arm_process_watcher`); `pending_watchers`
is only the fallback for processes registered before the gateway serves (checkpoint recovery) or
while it stops, drained at startup and post-turn. Agent-notify watchers send no user-facing
receipt (the agent's next turn is the report) unless the launching turn is still running at exit
— then the injection only queues a follow-up, so the concise receipt goes out immediately.

The idle completion watcher also drains `watch_match` / `watch_disabled`; no user follow-up is
required. Notify-off drains these without waking. Transport failures are retried; unavailable
durable completion owners/transports do not spend delivery attempts. A result whose source derives
another session key than its row names does: it is offered again until its attempts are used up, then
dropped. One whose `agent:` key cannot be parsed is dropped at once. Each drop logs one warning with
the delegation id (`WakeNotAccepted.settle_as`).
A restored webhook session is known by its key alone, so `_parse_session_key` keeps the whole
`webhook:{route}:{delivery}` chat id and `WebhookAdapter.prime_routing_cache` rebuilds the reply
destination from the route configuration before the turn starts. A destination that was rendered from
the payload is stored nowhere: its result is dropped, never answered into the log.
Profile-namespaced process events keep their owning adapter, including raw progress/final notices;
webhook events of every profile use the primary's listener. Adapter acceptance only
schedules a turn, so it never acknowledges a durable result. The event carries its settlement
(`completion_settlement.py`) as `_gateway_replay_completion`. Only three places deliver the row: the
launch of the agent run that receives the text (`run_turn_runner.py`, or the proxy's accepted
request), a confirmed handoff, and the stored transcript row of an API session. A result still
unsettled when its event's processing ends (`settle_finished_event`) reached no agent: its row
returns to pending, so an early return needs no settlement of its own.
`take_back_completions` reads such rows on every tick of the async-delegation watcher, for the
launch profile and each served one, so a running gateway delivers them without a restart; a draining
one takes nothing. A row whose source names no profile (rebuilt from an `agent:main` key, or a raw
API session) counts as the launch profile's: in the ledger of a profile served only as a secondary
it stays pending. `may_take_back` picks the rows: handed back by a gateway (`delivery_returns`), or
stored by a process that is gone. Any other pending row is still queued in a live process (CLI,
TUI), so never queue it here.
A restored copy that is refused, and any copy whose row another process claimed first, stays queued
with `_retry_at` (`postpone_retry`) and costs no query until then; a result that finished in this
process and is refused by its adapter is offered again on every watcher tick. A turn that ends
before its agent run, or is refused by the session cap or a drain, sends no notice for a result that
will be offered again. Code that takes an event out of the queue must run it, queue it again or
settle it.
`_clear_conversation_scope` hands back the results a reset drops, and the next
pre-flight decides by the parent session's end reason: `/new`, `/resume` and the reset after an
exhausted compression end the result, an idle or daily reset leaves it to the chat's new session.
A result holds a restart for at most 300 s from its publication (from its first acceptance if it was
restored): a return ends the hold but keeps that start for the next acceptance
(`async_delegation_restart.py`). A launched run is not proof that the
model or the final outbound reply completed. Internal events never interrupt, steer, merge or answer a
prompt. API-server async completions remain durable delivery rows, never autonomous new model turns.
Require the `admit_internal_event` receipt for completion/watch injection: a handler returning None is
not acceptance. Refused admission refunds every claimed batch sibling without spending an attempt,
except for a session key mismatch;
actual delivery errors keep their bounded retry policy. Recognized raw API routes resolve after
persisted messaging origins and defer quietly when unavailable; malformed routes still warn.

Responses history caps apply to the stored replay copy, not to the agent transcript. When
`history_tool_output_max_chars` rewrites a tool result, the copy drops its `api_content` sidecar
so `previous_response_id` cannot replay the uncapped text. Unchanged rows retain exact replay text.

Cron execution has its own session. Eligible continuable deliveries may mirror or seed the
reply-facing conversation: origin, origin-less home fallback, user-written bare-platform home,
or opted-in explicit targets. `all` expansions do not gain home mirror eligibility. Mirrored
briefs are labelled user turns appended at a turn boundary, preserving role alternation
(`cron/AGENTS.md`).

## Parked goals
<!-- guide: paths=*goal*.py -->

`_loop_wakeup_watcher` (`run_goals.py`, every 15 s, each served profile's store in its own scope) also
resumes a `/goal` whose wait has ended (`goal_wake.py`; the decision table is `internal/goalwake`). The
goal stays parked while the turn is only scheduled. An automatic goal is never woken: that would be a forced
turn on top of the one its delivery check may grant. The launch of the agent run ends the wait through
`replace_goal`, a compare-and-swap on the stored row, so a goal that was cleared, paused, replaced or
already resumed by an overlapping gateway vetoes the turn, which then ends without a word in the chat
(`turn_withdrawn`): any text would be judged as the goal's reply. `is_waiting()` clears a wait that is
over, so code that only asks opens the goal with `GoalManager(..., read_only=True)`. A process that still
owes the chat its completion turn is left to that turn, for at most 30 minutes; so is one that an older
or newer gateway of this home may own. Without a Go toolchain parked goals wait for the next message.

Go attaches an idle-only, local-only plan to each wake. The adapter and runner check live chat
ownership; a busy chat refuses the wake without queueing it or merging independent inputs. The
hub can register session ownership, but never receives the wake payload or its callback.

For proxy turns, the plan claims the goal by compare-and-swap immediately before POST, without
following redirects. A failed claim sends nothing. Only the native pre-launch drain or concurrency
error can restore the wait, and only if the released row is still current. A bare status or lost
connection proves nothing; do not replay a possibly accepted wake or send a synthetic goal reply.
Independent results use their own settlement. This is not exactly-once delivery: a crash between
claim and send (or between definite rejection and restore) can leave an unparked goal with no turn.

## Fleet version verification
<!-- guide: paths=status.py -->

Gateways stamp `code_sha`/`code_version` into `gateway_state.json` (`status.py`) so the updater can
verify a fleet.

## Profile scope (adapters, turns, and everything between turns)
<!-- guide: paths=platforms/*,authz_mixin.py,*identity*.py,*profile*.py,run.py,run_adapters.py,run_inbound.py,run_agent_cache.py,run_shutdown.py,run_turn.py -->

- **One identity per inbound event, canonicalized FIRST.** `gateway/session_identity.py::resolve_identity`
  answers "which bot received it / who may admit it / where does it run" ONCE per event and pins a
  frozen `RoutingIdentity` on the source (wire-invisible, like `_transport_adapter_ref`). Every
  ingress path calls the canonicalize seam before it derives a key: the adapter side
  (`platforms/base.py::_canonicalize` — `handle_message`, `_enqueue_text_event`, photo /
  album routing, `_handle_message_while_active`, every `_source_session_key`) and the runner side
  (`run_adapters.py::_canonicalize` — the per-profile / default message, busy and platform-event
  handlers, the adapter auth-check callback, `run_inbound.py::_hm_admit_event`). No key derivation
  before it; an unresolved identity under multiplexing (route to an unserved profile) is dropped
  with one WARNING at the first seam it reaches, never keyed into `agent:main`. `_transport_owner`,
  `_authorization_home_for_source`, `_resolve_profile_home_for_source`, `_session_key_profile` and
  `_resolve_profile_for_key` read the identity when present and fall back to their old chain only
  for sources nothing resolved (restored rows, hand-built sources). Never derive a second answer
  next to the identity; extend the object. `transport_profile` ≠ `runtime_profile` is normal
  (shared bot → routed satellite). A source copy goes through `session_identity.replace_source`
  so the identity travels with it (`_apply_topic_recovery` does).
- **Intake vs delivery adapter.** `authz_mixin.py::_intake_adapter_for(source)` is the bot that
  RECEIVED the event (live transport ref → relay socket → identity's `transport_profile`); it gates
  intake policy (ignored channels, relay fronting, re-dispatch of a still-live event) and fails
  closed to `None` for a source with no live provenance. `_delivery_adapter_for(source)` is the bot
  that ANSWERS — the receiving bot whenever known, else the unique owner of `(platform,
  runtime_profile)` via `_adapters_for_profile`. Never read `self.adapters[platform]` for a source;
  never add a third resolver. The matrix (`tests/gateway/test_multiplex_transport_matrix.py`):

  | Topology | runtime | intake | delivery |
  |---|---|---|---|
  | per-credential bot, no route | owner | owner adapter | owner adapter |
  | shared credential → satellite (`profile_routes`) | routed | receiving adapter | receiving adapter (`_is_shared_bot_satellite` after restart) |
  | shared bot → profile that owns its own bot | routed | receiving adapter | receiving adapter (conversation continuity; #70625's "routed bot" reading was not adopted) |
  | secondary-owned bot → `default` (`bot_profile`) | default (`agent:main`) | receiving adapter | receiving adapter |
  | restored / hand-built, no live provenance | stored `source.profile` | **`None`** | unique owner of `(platform, runtime)`; a disconnected secondary → `None`, never the default bot |
- **Identity survives the process.** `SessionEntry.transport_profile` (routing index +
  `sessions.transport_profile`, nullable, reconciled by `SCHEMA_SQL`) persists the receiving bot
  next to the key namespace; the namespace says where a lane RUNS, the column says which bot may
  DELIVER to it. Anything reviving a session from durable state (auto-resume, heartbeat restore,
  plugin injection, background-process events) reads `entry.origin` through
  `authz_mixin.py::_restored_source`, which re-pins a `RoutingIdentity(transport=None)` via
  `session_identity.restore_identity`; `_delivery_adapter_for` then delivers through that bot's
  adapter or nothing (never the default bot by heuristic). Rows without the column (pre-PR-5)
  keep the `_is_shared_bot_satellite` fallback until a message whose receiving bot is known arrives
  in that chat: `get_or_create_session` then records the bot in the entry, unless the session's own
  `sessions` row names another (`session_identity.transport_to_learn`). `session_route.py` hands a
  message to another chat's session only if every bot the entry and the row name is the one that
  received it; if they name none it is unknown and refused, never derived from `origin.profile` or
  the key namespace. The durable comeback markers carry the same
  contract across the process boundary: `.restart_notify.json` and the `.shutdown_notify.json`
  warn/comeback pair persist the receiving bot as `transport_profile` next to the runtime
  `profile` (the ⚠️ pass warns and dedupes per `(platform, chat, thread, transport_profile)`),
  and both comeback paths resolve delivery through the persisted owner with fail-closed
  semantics — a named-but-disconnected secondary is skipped, never impersonated by the default
  bot. Markers written before the field existed keep the legacy resolution (requesting profile /
  shared-bot-satellite for restart, primary adapters for shutdown). Deferred callbacks capture the identity/home at
  command time (deferred picker callbacks); `_run_in_executor_with_context` carries the scope over thread
  hops. Relay: `_with_scope` echoes the routed `profile` on every outbound frame and `follow_up`
  derives it from the key namespace so the connector stamps it on the next `passthrough_forward`.
  Ambient `get_active_profile_name()` reads in `gateway/` are boot-only and marked
  `# launch profile, pre-identity`; a path with an identity reads `identity.runtime_profile`.
- **Token locks.** An adapter that connects with a unique credential (bot token, API key) calls
  `acquire_scoped_lock()` from `gateway.status` in `connect()`/`start()` and `release_scoped_lock()`
  in `disconnect()`/`stop()`, so two profiles cannot share one credential. Canonical:
  `plugins/platforms/irc/adapter.py`.
- **Multiplex profile-scoped env reads MUST fail closed — never borrow from `os.environ`**
  (`agent/secret_scope.py`; #72348, #86905). Under `gateway.multiplex_profiles`, `os.environ` holds
  the DEFAULT profile's values; a secondary profile's `.env` exists only in its secret scope,
  bound per profile *activity* by `_profile_runtime_scope` (turn, callback, eviction, tick — never
  only "per turn"). All profile-level env config — credentials
  (`app_secret`, tokens) AND authorization (`FEISHU_ALLOWED_USERS`, `{PLATFORM}_ALLOW_ALL_USERS`,
  `GATEWAY_ALLOW_ALL_USERS`, `group_policy`, `allow_bots`) — is read scope-aware: adapters via
  `gateway.platforms._shared.get_scoped_secret` (the ONE implementation; adapters import it as
  `_get_scoped_secret`; `extra_or_secret` / `seed_extra_from_env` / `env_is_connected` build on it),
  gateway authz via `_shared.platform_gate_env` (imported by `authz_mixin.py` as `_auth_env`). Scope installed +
  multiplex active → a scoped miss returns the **default**, NEVER `os.environ` (a leaked allowlist
  skips the allow-all check and silently rejects every secondary-profile sender, #86905). The
  unscoped default-profile path (`UnscopedSecretError`) and single-profile deployments keep the
  `os.environ` read — there it IS the profile's own value. Never re-implement the reader in an
  adapter (the `try get_secret / except UnscopedSecretError: os.getenv` shape drifts into a
  fallback-after-miss leak); import the shared one. `tests/gateway/test_shared_platform_boilerplate.py`
  asserts every plugin's `_env_enablement` reads only through it.
- **Scope is bound per profile activity, not per turn.** `run.py::_profile_runtime_scope(home)`
  wraps a routed turn (`run_turn.py::_profile_scope_for_source`); the same binding wraps every path
  that touches a session's home, secrets or terminal scope with no turn on the stack: release and
  eviction (`run_agent_cache.py::_run_release_in_profile_scope` — TTL, LRU and memory-pressure
  eviction all route through it so `on_session_end`/memory flush hit the OWNING profile's provider),
  shutdown (`run_shutdown.py::_finalize_session`), post-turn media delivery
  (`platforms/base.py::_media_delivery_scope`), deferred callbacks (pickers, reactions — capture the
  routed home at command time, re-enter the scope in the callback), notifiers and outbound webhooks.
  Resolve the owning home from the session record (`profile_home`, `agent:<profile>:` key), never
  from `os.environ`, which holds the launch profile. Why: eviction that flushed under the launch scope
  wrote a secondary profile's memories into the default profile's store, silently.
- **`multiplex_profiles: false` is not "no scope ever".** A native hosted room serving a second
  profile flips the process-wide guard (`tui_gateway/launch_profile_policy.py::
  activate_multi_profile_hosting`) inside the gateway process, after the adapters were wired; every
  standalone entry point (`run_turn.py::_profile_scope_for_source`, the primary adapter's message /
  busy / platform-event handlers via `run_adapters.py::_standalone_scoped`) then binds the launch
  profile's OWN scope through `run_turn.py::_standalone_launch_scope` — `.env` over the env frozen at
  activation, never a `.env`-only rebuild (systemd / `op run` keys have no file) and never live
  `os.environ`. Gate a new standalone path on that helper, not on the config flag (#112878).
- **Hooks and observers register per served profile.** `builtin_hooks/`, `agent/shell_hooks.py::
  register_from_config` and lifecycle observers are prepared under each profile's scope at startup
  and on profile add/remove; idempotence keys include the profile, and `hooks/` paths resolve at call
  time (a module constant freezes to the first importer).
- **Adapter YAML never reaches `os.environ` under multiplex.** `platforms/_shared.py::
  apply_yaml_bridge` seeds `PlatformConfig.extra` and skips the environ write under a secondary
  profile's scope; gate/allowlist reads go through `platform_gate_env`. A `if not os.getenv(X):
  os.environ[X] = …` bridge is first-profile-wins across the process — test two profiles with
  conflicting flags before touching precedence.
- **Unserved is reported, never silent.** Shared-ingress platforms (WhatsApp bridge, Relay) run on
  the default profile only; a secondary enabling one is logged once with the remedy and stamped
  into runtime status (`run_adapters.py::_note_unserved_secondary_platform`). `needs_attention` is
  set and cleared at the single writer (`_update_platform_runtime_status`) on the connect path.

## Tests
<!-- guide: core -->

`tests/gateway/`. Adapter tests exercise the real delivery path with a fake transport; never
assert on hardcoded platform lists or command counts (root: no change-detectors). Session-key and
guard behaviour are invariants worth a test; platform API quirks belong in connector comments +
tests, not in prose.
