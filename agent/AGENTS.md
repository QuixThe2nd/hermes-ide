# agent/ — AIAgent, turn loop, prompt, compression

Applies on top of the root `AGENTS.md` (prompt-caching invariant, facade + siblings rules).

## Shape
<!-- guide: core -->

`run_agent.py` is the public facade: `AIAgent` is assembled from mixins (`agent/turn_facade.py`,
`client_lifecycle.py`, `stream_delivery.py`, `session_persistence.py`, `compression_facade.py`, ...).
Construction runs `agent/agent_init.py::init_agent`; a turn is
`agent/conversation_loop.py::run_conversation`, which `AIAgent.run_conversation` forwards to after
taking the session turn lease (`turn_facade_lease.py`). `AIAgent.__init__` takes ~60 parameters
(credentials, routing, callbacks, session context, budget, credential pool, ...) — read
`run_agent.py` for the list; the subset you usually touch: `base_url`, `api_key`, `provider`,
`api_mode` (`"chat_completions" | "codex_responses" | ...`), `model` (empty → resolved from
config/provider later), `max_iterations` (default 500, shared with subagents),
`enabled_toolsets`/`disabled_toolsets`, `quiet_mode`, `save_trajectories`, `platform`
(`"cli"`, `"discord"`, ...), `session_id`, `skip_context_files`, `skip_memory`, `credential_pool`.
`chat(message) -> str` is the simple interface; `run_conversation(user_message, system_message=None,
conversation_history=None, task_id=None) -> dict` returns `final_response` + `messages`.

## Agent loop (`agent/conversation_loop.py` + `agent/turn_*.py`)
<!-- guide: paths=conversation_loop.py,turn_*.py,*tool_executor*.py,iteration_budget.py -->

Entirely synchronous, with interrupt checks, budget tracking, and a one-turn grace call:

```python
while (api_call_count < self.max_iterations and self.iteration_budget.remaining > 0) \
        or self._budget_grace_call:
    if self._interrupt_requested: break
    response = client.chat.completions.create(model=model, messages=messages, tools=tool_schemas)
    if response.tool_calls:
        for tc in response.tool_calls:
            messages.append(tool_result_message(handle_function_call(tc.name, tc.args, task_id)))
        api_call_count += 1
    else:
        return response.content
```

Each phase of an iteration is its own sibling, so a change to (say) overflow handling touches one
~600-line file: `turn_preflight*`, `turn_iteration_prep`, `turn_request_assembly`/`turn_api_request`,
`turn_api_call`, `turn_api_error`, `turn_response_intake`/`turn_response_check`,
`turn_empty_response`, `turn_tool_round`/`turn_tool_validation`, `turn_overflow`,
`turn_truncation`, `turn_context_compaction`, `turn_recovery`, `turn_retry_state`,
`turn_stop_gates`, `turn_liveness`, `turn_usage`, `turn_final_response`, `turn_finalizer`,
`turn_summary`. Find the phase with `grep -rn "def X" agent/turn_*.py`.

Messages use OpenAI format `{"role": "system|user|assistant|tool", ...}`; reasoning content is stored
in `assistant_msg["reasoning"]`.

**Agent-level tools** (`todo`, `memory`, ...) are intercepted by `agent/tool_executor.py` through the
`INLINE_TOOL_EXECUTORS` table in `agent/inline_tool_executors.py` before `handle_function_call()`.
Adding one: register in that table (no `if name == ...` chain); `tools/todo_tool.py` is the pattern.

## Message-flow invariants (every change is reviewed against these)
<!-- guide: core -->

- **Prompt caching must not break.** Never alter past context, change toolsets, reload memories,
  or rebuild the system prompt mid-conversation. The system prompt is byte-stable for the life of
  a conversation; the ONLY context mutations are compression and the cold-cache trim (below), which
  runs only when the provider cache has already expired. Anything that must inject content
  mid-conversation rides a **user message or tool result**, never the system prompt: skill slash
  commands (`agent/skill_commands.py`) inject as a user message; subdirectory `AGENTS.md` hints
  (`agent/subdirectory_hints.py`) append to the tool result, only the sections the call needs and the chat
  does not show yet (`agent/guide_sections.py`; at most `_MAX_HINT_CHARS` per file, the rest is listed by line
  range; cutting a single oversized section is logged, never queued as a chat status warning —
  `context_file_max_chars` does not raise that cap).
- **Strict role alternation.** Never two same-role messages in a row; never a synthetic user
  message injected mid-loop. The one exception is `/steer`, delivered as a standalone user row
  after a tool result (`assistant(tool_calls) → tool → user` is legal on every provider path) —
  never smeared onto the already-persisted tool row, which append-only persistence would leave
  divergent from the live request. Cron deliveries live in their own session for this reason.
- **JSON snapshots are not replay storage.** If the legacy snapshot writer is explicitly enabled,
  it applies the same text redaction policy to `content` and `api_content` on the snapshot copy.
  This does not redact the canonical SQLite transcript or change the model's replay bytes.
- **Context files** (`agent/prompt_builder.py`) load from the CWD only at startup and are capped
  (`CONTEXT_FILE_MAX_CHARS` / dynamic cap from the context window / `context_file_max_chars`).
  Never load an install-tree `AGENTS.md` as project context (PR #64611); subdirectory hints reject
  paths outside the working dir so `~/.codex/AGENTS.md` / `~/.claude/CLAUDE.md` never mix in.
- **`_last_resolved_tool_names` is a process-global in `model_tools.py`.** `_run_single_child()`
  in `tools/delegate_tool.py` saves/restores it around subagent execution; code reading it may see
  a temporarily stale value during child runs.

## Compression (`agent/compression_facade.py`, `conversation_compression.py`, `turn_context_compaction.py`)
<!-- guide: paths=*compress*.py,*compaction*.py,*trim*.py -->

Manual `/compress` on every surface (CLI, gateway, TUI, ACP) runs through
`agent/conversation_compression_manual.py::compress_now` (one parser for `here [N]` / focus /
`--preview` / `--aggressive`; surfaces only parse their own argv, install `after_messages` and render).

Two layers: gateway session hygiene (85% threshold) and the agent `ContextCompressor` (50%,
configurable; per-model overrides; failure cooldown after provider-proven overflow). The algorithm
prunes old tool results first (no LLM call), then picks boundaries, then generates a structured
summary with the `auxiliary` compression model. In-place compaction keeps a single stable session
id; native Responses/Codex compaction paths are provider-specific. A stalled summary stream retries
once on `auxiliary.compression.fallback_chain`, and a repeated stall (a stall-class failure already on
the cooldown ladder) ends with the deterministic fallback summary through the same pipeline — never a
prune committed outside the lease/fence. Compression is the sanctioned
cache break — keep it the only one. Full detail:
`website/docs/developer-guide/context-compression-and-caching.md`.

The cold-cache trim (`cold_cache_trim.py`, `compression.trim_after_cache_expiry`) is not a cache break:
at turn start, only when the last recorded provider send, last stored reply, and other stored messages
are older than the cache lifetime. The send time is kept on the agent and, only while trimming is enabled,
stored before dispatch; the trim uses the newer of the two. Storing it fails open: it waits at most 250 ms
for the locks, a failure is logged once per outage, and the request goes out regardless. Only a retired
request (`RequestRetiredError`: cancelled, or its agent moved to another session) is not sent. An unknown
time (older database, trimming was off, failed write before a restart) leaves the reply/message guards,
which cannot see a send that died without a reply. A send recorded just before cancellation may
conservatively keep a conversation warm. Every request that sends the session's prefix must reach
`record_model_send`: chat requests go through `_send_chat_request`, the MoA facade records its own after the
advisors, and a same-model fork (`/btw`, background review) records for its parent through
`lend_prompt_prefix`. Requests with a prompt of their own (auxiliary calls, routed forks) are not recorded. A
branch starts with its parent's send time.

`hermes_state_trim.py` replaces eligible results in one transaction. The note keeps the original
row's place; a new inactive `compacted = 2` row keeps the exact payload and API sidecar. Undo hides it
with `compacted = -1`; restore makes it recoverable again. Recovery addresses are always negative, so none can
name an ordinary scroll row; a positive `around_message_id` is a plain scroll. Profile repair keeps the address
and remaps the physical pointer. A retry keeps the source when it cannot verify the destination; missing or
ambiguous originals cannot be synthesized. Restore a pre-move SQLite snapshot if an older repair already
deleted the only usable copy.

A note names its original in its own `display_metadata`: row id (`trimmed_original`), negative recovery anchor
(`trimmed_anchor`) and the original's timestamp (`trimmed_timestamp`). All three are required; without one the note
is damaged and leads to no row. Any key of `message_metadata.TRIM_NOTE_KEYS` that is left on a hidden tool row still
marks it as a note (`has_trim_note_keys`, SQL `IS_NOTE_SQL`), so exports and moves refuse it instead of taking the
note for the result. Its text alone never does: a result may quote a note. A rewrite or undo spares every original a
live note names and, if that note does not lead to its own, all originals of its `tool_call_id`, undone ones too
(`_spared_originals`). Sparing never links them.

One rule matches note and original, in Python (`_note_reference`, `_with_originals_shown`) and SQL
(`_KEPT_FOR_DISPLAY_SQL`): the session in the note's link, that id, that time and the `tool_call_id`, all with the
types the trim writes. A live note needs a kept original; an archived or undone copy may also name an undone one,
so archives show what they show without a trim, while exports leave that row out. Change the two sides together;
`tests/gateway/test_trim_undo_export.py` compares them. A numeric id alone proves nothing, and the note's own
timestamp may not be used: the gateway's history builder drops it and the next compaction stores a new one. A
history builder or rewriter must keep the content, `tool_call_id`, `display_kind` and `display_metadata` of a tool
message, or expand it with `materialize_trimmed_history`.

The turn that trims returns a transcript whose old rows differ from the history its caller passed in.
`agent._trimmed_results` records each replacement of the turn: note text to the digest of the result it replaced. The
API server finds the start of the turn with it (`_same_transcript_prefix`). Do not accept a changed row without it.

The `session_search(...)` call in a note is written by `message_metadata.recovery_call` and read by
`read_recovery_link`, nowhere else (`internal/coldtrim` `Note` and `_LINK_MATCHES_SQL` are the Go and SQL twins).
Characters of a session id that would end or change the quoted argument are written as `\u00XX`.

A kept original has a higher row id than the messages after its result, and it is not a message: a query on
`messages` that picks a chat's newest row or counts its messages needs `active = 1` or `NOT_AN_ORIGINAL_SQL`
(`SessionDB.NOT_AN_ORIGINAL_SQL` in plugins, `newest_message_ids_sql` for the newest row).

Rotation (`publish_compression_child`) copies every original its notes name into the child and points the
notes at the copies, so no delete, prune or cascade of an earlier session can take a result from a later one.
Children rotated by older versions still look their originals up in the sessions they were compacted from.
The compressor never shortens a note: its text is the only way back to the original. An original that is
already gone never blocks compaction; reading it back then reports it unavailable.

Portable exports materialize exact results and keep archived results out of replay; they do not preserve
live recovery links or rewind state. A batch export leaves out and names a session whose original is gone.
Trace exports expand results still in active history; use session JSONL for retained archives.
`clarify`, `todo` and `todo_list` results are never shortened; failure detection uses the tool's own
envelope, not diagnostic text a successful command printed.
`cache_lifetime()` decides the lifetime from the route in use at that moment: the marker TTL when this
client adds `cache_control`, else `prompt_caching.automatic_cache_lifetime_seconds`. `_use_prompt_caching`
false means "no markers", not "no cache"; `_cache_disabled` is the operator's off switch. The Go
contract is `internal/coldtrim`; both sides assert `testdata/trim_cases.json`, so change them together.

## Model and provider resolution
<!-- guide: paths=model_*.py,auxiliary_*.py,provider_*.py,credential_*.py,fallback_*.py -->

- Runtime provider/model resolution and its precedence: `website/docs/developer-guide/provider-runtime.md`.
  Provider profiles are plugins (`plugins/model-providers/<name>/`, see `plugins/AGENTS.md`);
  `agent/model_metadata.py` holds context lengths and capabilities.
- **Auxiliary (side-LLM) work** — curator, vision, embedding, title generation, session_search,
  compression — resolves through `agent/auxiliary_client.py::_resolve_auto_route`; each task can pin
  its own `provider/model/base_url/reasoning_effort` under `auxiliary:` in config.yaml.
- Fallback models and credential pools are resolution-chain code: E2E them with real imports
  against a temp `HERMES_HOME`, not mocks (root rubric).

## Memory, context engines, curator
<!-- guide: paths=memory_*.py,context_engine.py,curator*.py,image_gen_*.py,*_scope.py,title_generator.py,delegation_context.py -->

`agent/memory_provider.py` (ABC) + `agent/memory_manager.py` (orchestrator) drive memory-provider
plugins; `agent/context_engine.py` drives context-engine plugins; `agent/image_gen_provider.py`
image-gen plugins (all in `plugins/AGENTS.md`). `agent/curator.py` + `curator_backup.py` implement
the skill curator (`skills/AGENTS.md`). Cron sessions pass `skip_memory=True` by default — memory
providers intentionally do not run during cron.

- End-of-session memory extraction and provider `on_session_end` run wherever the session ends —
  turn, eviction, shutdown, `tui_gateway` teardown — and the CALLER binds the owning profile's scope
  first (`_run_release_in_profile_scope`, `_session_profile_runtime_scope`); the agent never derives
  its home from `os.environ` at flush time (`Path(_session_db.db_path).parent` is the ground truth).
  Provider background work starts through `memory_provider.py::spawn_context_thread` (copies the
  contextvars), never a bare `threading.Thread`; `title_generator.py` is the shape.
- `agent/secret_scope.py::get_secret` fails closed (`UnscopedSecretError`) only after
  `set_multiplex_active(True)`; the gateway, cron, migrate and `serve` set it. A new multi-home host
  must too, or every guard is silently off. Isolation is BETWEEN profiles; children inherit via
  `copy_context`; a child's `UnscopedSecretError` is a spawn-site bug, never grounds for an
  `os.getenv` fallthrough. Delegated children carry `delegation_context.py::
  DELEGATED_CHILD_ENV_MARKER` to identify their delegated runtime environment.

## Tests
<!-- guide: core -->

Loop/phase tests go in `tests/agent/`; patch the binding the phase actually reads (siblings often
`from run_agent import X` inside the function — root "patch where production reads"). Assert
message-shape invariants (alternation, byte-stable system prompt) rather than snapshotting prompt
text.

Long-form: `website/docs/developer-guide/agent-loop.md`, `prompt-assembly.md`,
`context-compression-and-caching.md`, `provider-runtime.md`, `session-storage.md`,
`subagent-lifecycle-api.md`.
