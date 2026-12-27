# tools/ + toolsets.py + model_tools.py — model tools

Applies on top of the root `AGENTS.md`: settle the **Footprint Ladder** before adding anything here.
Most capabilities should NOT be core tools. Long-form: the adding-tools developer guide,
`tools-runtime.md`.

## Registry and discovery

`tools/registry.py` has no deps and is imported by every tool file; each `tools/*.py` calls
`registry.register()` at import time; `model_tools.py` imports the registry and triggers discovery
(`discover_builtin_tools()`), then `run_agent.py`, `cli.py`, `batch_runner.py`, `environments/`
consume it. Any `tools/*.py` with a top-level `registry.register()` is imported automatically — no
manual import list. A tool that is a whole package (`tools/connectors/`) registers from
`tools/<pkg>/tool.py`, the only file discovery scans inside a package; every sibling in the package
is a library by construction, and the package needs an `__init__.py` or discovery skips it with a
warning (setuptools would drop it from the wheel). The registry handles schema collection, dispatch (`handle_function_call()`),
availability (`check_fn`, TTL-cached process-wide), and error wrapping. **All handlers return a JSON
string.**

## Adding a core tool (2 files) — only when the user is explicitly contributing a core tool

For custom/local-only tools do NOT edit core: create `~/.hermes/plugins/<name>/plugin.yaml` +
`__init__.py` and call `ctx.register_tool(...)`; plugin toolsets are discovered automatically and
toggled without touching `tools/` or `toolsets.py` (`plugins/AGENTS.md`).

1. `tools/your_tool.py`:
   ```python
   from agent.secret_scope import get_secret
   from tools.registry import registry
   def check_requirements() -> bool: return bool(get_secret("EXAMPLE_API_KEY"))
   def example_tool(param: str, task_id: str = None) -> str: return json.dumps({"success": True, ...})
   registry.register(name="example_tool", toolset="example",
       schema={"name": "example_tool", "description": "...", "parameters": {...}},
       handler=lambda args, **kw: example_tool(param=args.get("param", ""), task_id=kw.get("task_id")),
       check_fn=check_requirements, requires_env=["EXAMPLE_API_KEY"])
   ```
2. `toolsets.py`: add the name to `_HERMES_CORE_TOOLS` (all platforms) or a new toolset. **Required**
   — discovery registers the schema, but a tool is only exposed if a toolset names it.
   `_HERMES_CORE_TOOLS` is the default bundle every platform's base toolset inherits, not dead code.

Rules for tool code:
- **Schema descriptions must not name tools from other toolsets** (`browser_navigate` saying "prefer
  web_search"). Those tools may be unavailable (missing key, disabled toolset) and the model
  hallucinates calls to them. Cross-references are added dynamically in `get_tool_definitions()` in
  `model_tools.py` — see the `browser_navigate` / `execute_code` post-processing blocks.
- **Paths in schema descriptions use `display_hermes_home()`** (schema is built at import; under
  multiplex it shows the launch home, which is display-only). **State files use `get_hermes_home()`**
  at call time, never `Path.home()/.hermes` and never a module constant, so each served profile gets
  its own state.
- **No `offset`/`limit` on instructional tools** (skills, prompts, playbooks) — models read page 1
  and skip the rest (root rubric).
- **`display_args` names arguments that do not change what the call does** (a progress phrase, which
  `terminal` also keeps to name a background result). Loop detection ignores them, so a reworded
  phrase cannot hide a repeated call. Leave the phrase counted when the result does not show whether
  the action progressed: `browser_press` Tab answers the same each time.
- **`check_fn` answers reachability/opt-in for the profile it runs under, never surface.** Results
  are TTL-cached in `registry.py::_check_fn_cache` keyed by `hermes_home_key()`, and one process
  serves many sessions AND many profiles: a probe reads credentials through
  `agent.secret_scope.get_secret`, never bare `os.getenv` (that answers with the launch profile's
  `.env` for everyone). The registry classifies an `UnscopedSecretError` from
  `current_secret_scope()` at the catch site — a boot-time probe with no scope is DEBUG, not a
  traceback. GUI-only tools go in a named toolset (`desktop_ui`, `project`) folded in by
  `_load_enabled_toolsets(platform)` (root: capability is a property of the SESSION).
- **Agent-level tools** (`todo`, `memory`) are intercepted before `handle_function_call()` via the
  `INLINE_TOOL_EXECUTORS` table (`agent/inline_tool_executors.py`; `agent/AGENTS.md`).
- **`_last_resolved_tool_names`** is a process-global in `model_tools.py`; `_run_single_child()` in
  `delegate_tool.py` saves/restores it around child runs — readers may see it stale mid-delegation.
- New tools integrate with existing setup UX (`hermes tools`, `hermes setup`, auto-install) rather
  than a raw env var; secrets go in `OPTIONAL_ENV_VARS` (`hermes_cli/AGENTS.md`).

## Toolsets (`toolsets.py`)

Single `TOOLSETS` dict. Keys today: `browser, clarify, code_execution, cronjob, debugging,
delegation, discord, discord_admin, feishu_doc, feishu_drive, file, homeassistant, image_gen,
memory, messaging, moa, rl, safe, search, session_search, skills, spotify, terminal, todo,
video, vision, web, yuanbao` (don't assert the list in tests). Per-platform enable/disable via
`hermes tools` (curses) or `tools.<platform>.enabled/disabled` in config.yaml. Browser tools always use
Camofox; set `CAMOFOX_URL` and optionally `CAMOFOX_API_KEY` to connect.

## Backends and providers inside tools/

Several tools front pluggable backends: terminal environments in `tools/environments/` (local,
ssh; `terminal_tool_backends.py`, plugin providers via `agent/terminal_env_registry.py`),
Camofox browser support (`browser_tool.py`, `browser_camofox.py`, lifecycle/snapshot/policy siblings),
MCP client (`mcp_tool_*.py`: config, discovery, transport, registration, content, errors),
skills hub sources (`skills_hub_official.py`
`OptionalSkillSource`). Adding a backend = a new sibling or provider entry in the existing table,
never an `elif` on a backend name (root shape rules). Remote-backend file visibility problems are
fixed at the mount, not by adding a tool.

**Native vision embeds are history, not one-shot payloads.** `vision_tools.py::_vision_analyze_native`
(and the Camofox screenshot path in `browser_tool.py`) bake the image
into a tool result that is re-sent on every later API call. Size and repeat policy live in
`vision_tools_history_budget.py` (config section `vision`: `embed_target_bytes`, `max_calls_per_image`);
the repeat counter is keyed on (session id, resolved source) so region crops share their file's count,
and its default cap applies only inside `agent.delegation_context.is_delegated_child_process_context()`.
Put new embed-cost rules there, never a second counter in a tool.

**Every spawn goes through one env builder.** `environments/local.py::build_subprocess_env` (+
`hermes_constants.apply_subprocess_home_env`, `env_passthrough.py::resolve_passthrough_value`) is
how a terminal, `execute_code`, background process, delegation child, ACP or MCP stdio child gets
its environment; a child that acts FOR the served profile (`hermes -p X` workers, `key_cmd`
helpers, browser drivers, Bot Chat relay turns) uses `environments/local.py::
served_profile_child_env(target_home=, inherit_credentials=)`: launch-profile `.env` /
`TERMINAL_*` residue dropped (`strip_launch_profile_env`), the target home pinned, only the
target's own secrets overlaid. `os.environ.copy()` / `dict(os.environ)` pins the launch profile;
contextvars do not cross process boundaries, so resolve before `Popen`. A child's
`UnscopedSecretError` is a spawn-site bug, never a reason to add environ fallthrough. New threads
from scoped code use `agent.memory_provider.spawn_context_thread` (a bare `threading.Thread`
drops the scope). **MCP read-only annotations are connection-scoped:**
`mcp_tool_registration.py::_record_tool_annotations` records discovery metadata on the shared
connection, and `mcp_tool_handlers.py::_tool_is_read_only` uses it only for transport retry safety.

**Background-process teardown signals the parent first.** `process_registry.py::ProcessRegistry.
_terminate_host_pid` snapshots the descendants, SIGTERMs only the recorded parent, waits
`terminal.daemon_term_grace_seconds` for it to exit and reap its own children, then SIGTERMs the
snapshot survivors and SIGKILLs whatever ignored both (so a supervisor that reaps its tree — a
Chromium/Electron browser reaping its zygotes, a shell trap — exits cleanly, while a shell whose
children ignore SIGHUP still leaves no orphan). Never SIGTERM descendants before the parent: killing
a browser's zygote mid-shutdown turns exit 0 into a SIGTRAP core dump. `_stop_systemd_unit` (scope
teardown, kills the worker cgroup) runs only after that PID kill in `kill()`, or on a parent already
proven dead/recycled (`session.exited`, `_signal_kill` recycled-PID path, checkpoint recovery) —
it is never the first signal a live parent receives.

**Several processes share one `processes.json`.** During an overlap restart the old gateway drains
while its successor already runs, and CLI sessions write the same file. `process_registry_checkpoint.
py` stamps each entry with the process tracking it and merges every write under
`processes.json.lock`: never overwrite the file, and never drop another live owner's entry. A starting
gateway claims the entries before it recovers them. A closing one calls `release_to_successor`
before anything that kills processes, so whatever the successor owns or can still adopt survives;
without a live successor everything is killed as before, except the runs a later gateway takes over
(`async_delegation_handover.py::units_left_running`). An entry whose systemd unit could not be
asked about or stopped keeps its claimer's stamp and stays listed until a later startup settles it. A
write only ever keeps such an entry, never adds it back: if it is missing, it belongs to another
profile's file or a successor settled it. The file is per profile: a multiplexer does
both for every served profile too (`gateway/run_profile_reconcile.py::run_in_secondary_profiles`).

**A detached run is finished by the next gateway.** The omp or claude process of a coding lane, and that
of a background `delegate_claude_agent`, runs in its own systemd unit, so it outlives the gateway that
waits for it. Before each launch the run is named on its delegation's ledger row
(`task_json.detached_run`, `async_delegation_handover.py::record_detached_run`). Once the row's owner
process is gone, the gateway serving that profile takes the row over and runs the normal code again,
which waits for the recorded unit instead of launching one (`delegate_lane_tool.py::resume_lane`,
`claude_agent_tool.py::resume_claude_background`): parsing, resuming, review, receipt and delivery have
one implementation. The row also carries what a resume depends on (start time, `restores`, `dropped`, a
lane's `claude_soul_file`): add any new such state there and read it with a default, since rows of the
previous version lack it. Never put a key or an environment value there. A file the run reads belongs
to the run, not to the gateway: whoever sees the run end removes it. Only that row reports the run; the
process entry of an omp run has no watcher, and a claude run has no entry. A closing gateway does not
interrupt such a delegation (`async_delegation.py::interrupt_all`): between two runs that would report the
first one's failure as the result. Nor does a restart wait for it: it has no time limit, and the next
gateway can finish it. `/stop` still ends it. A run the row could not name belongs to this gateway alone:
the restart waits for it, and a forced stop ends it. omp exits when its stdin closes, so a goal lane
runs `omp_goal_driver.py` in the unit: it holds omp's pipes, keeps the timeout and prints the goal's
state, whose last line is the result (`delegate_tool_omp.py::_collect_detached_goal`). The model completes
the goal with a tool call and writes its report after it, so the driver reads on until omp's terminal
`agent_end`, for at most `_REPORT_SECONDS`. However that wait ends, the goal stays completed.
`recover_abandoned_delegations` leaves such rows alone, because CLI starts call it too. Subagent lanes
record no run and still end as "outcome unknown". A gateway older than a row's kind of run cannot finish
it: after a downgrade a claude lane starts a second run, a background claude run and a goal lane report a
failure.

**A recovered process reports only what it recorded.** Nobody can wait for a process another gateway
started. A harness service writes its exit code next to its output (`<output>.code`; the output is
`ProcessSession.output_path` or the row's `detached_run.stdout`), and the exit notice or the delegation's
result reads both. Without such a record the exit code stays None: never fill in 0, nor any other code.
Most likely somebody stopped the unit, so such a run is not started again either. The gateway that
launched the run waits for it in a turn. If it got the result (`receipt_path` exists), no other gateway
reports it. While it lives without a receipt, the others keep the run listed and wait.

## Delegation (`tools/delegate_tool.py`)

Spawns a subagent with isolated context + terminal session; the parent waits for the summary unless
`background=true`, which returns a delegation id and re-enters the result via the async-delegation
completion queue. Shapes: single (`goal` + optional `context`, `toolsets`) or batch (`tasks: [...]`,
concurrency capped by `delegation.max_concurrent_children`, default 3). A background batch returns as ONE
completion by default; with `delegation.independent_completions` it is split into completion **units**
(`delegate_tool_dispatch._units_of`): tasks sharing a `group` join and report together; each ungrouped
task reports alone as it finishes. Units of one call share ONE pool slot (`slot_key` in
`async_delegation._dispatch`) — never count units against capacity; the executor is sized by live UNITS
and the stall clock arms when the runner starts, so a queued unit is never judged stalled. Roles: `leaf` (default;
no `delegate_task`, `clarify`, `memory`, `send_message`, `cronjob`; keeps `execute_code`) and
`orchestrator` (keeps `delegate_task`; gated by `delegation.orchestrator_enabled`, bounded by
`delegation.max_spawn_depth`, default 2). Config knobs under `delegation:`:
`max_concurrent_children, independent_completions, max_spawn_depth, child_timeout_seconds, orchestrator_enabled,
inherit_mcp_toolsets, max_iterations`. **Child processes:** a child's background
processes are killed at its teardown and their notices are suppressed in the parent; `process_manage(action="handoff")`
(children only) flips `ProcessSession.owner_task_id` to the parent under the registry lock
(`process_registry.transfer_ownership`) so the completion routes and reaps by the new owner; un-handed leftovers land on
the result as `orphaned_processes`, exited-but-never-read notify processes as `unread_completions` (`_ChildRun.account_background_processes`, before `cleanup` kills them). **Durability:** background
delegation is process-local; work that must survive restart uses `cronjob` or
`terminal(background=True, notify_on_complete=True)`. **Stop fan-out:** a turn's hard interrupt reaches only
`_active_children`; background units are detached at dispatch, so every stop surface (gateway `/stop` busy AND
idle paths, TUI `session.interrupt`, ACP `cancel`, CLI `/stop` via `interrupt_all`) calls
`async_delegation.interrupt_for_session` too. Depth>0 delegations are always synchronous
(`_model_background_value`), so the stop recurses through the child's own `_active_children` fan-out; an
interrupted entry's `summary` is the child's last real assistant text (`_build_result_entry`). `delegate_agent`
`action="list"`/`"stop"` also reaches the live background runs of `async_delegation.CODING_RUN_KINDS`
(`delegate_claude_agent` and the lanes) of the calling conversation by their `deleg_*` id; none of them can be steered.
A stop sets the interrupt bit of the delegation's worker thread: whatever waits there for a run has to poll it.
The wait for a child does not poll it, so a lane with the subagent harness ends its child through its
`interrupt_fn` (`delegate_tool_registry.interrupt_lane_children`).
API: see the subagent-lifecycle developer guide.

## Tests

`tests/tools/`. Test the handler through the registry (real dispatch), not the bare function only;
assert contracts ("every registered tool has a toolset", "no schema description names a tool from
another toolset") rather than tool counts. Approval/security-boundary tools are E2E'd with real
imports against a temp `HERMES_HOME` (see `tests/tools/test_approval_config_readonly.py`).
