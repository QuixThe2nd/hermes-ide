---
sidebar_position: 16
title: "Persistent Goals"
description: "Automatic standing goals: task-like messages set a goal, and Mesmer checks after each turn whether what you asked for was delivered. Our take on the Ralph loop."
---

# Persistent Goals (auto-goal)

A standing goal gives Mesmer an objective that survives across turns. Every
eligible message is classified by a Jev Decisions model
(`jev-preview` via the litellm proxy): task-like messages **start a goal
automatically**, follow-up task messages extend it, approvals resume a paused
loop, and chases reopen work that finished or stalled. A retrospective pass
reclassifies the completed exchange for comparison only; it never starts a goal.
After every turn a [delivery check](#the-delivery-check-automatic-goals) asks
whether your request was finished, whether Mesmer is waiting for you, and
whether the rest is already running in the background. Only when all three
answers are no does Mesmer continue by itself, once per message from you.

The interactive CLI also has an explicit `/goal <text>` command. It keeps
working across turns under an LLM judge until the goal is achieved or the turn
budget runs out. Sections below say when they apply only to `/goal`.

It's our take on the **Ralph loop**, directly inspired by
[Codex CLI 0.128.0's `/goal`](https://github.com/openai/codex) by Eric Traut
(OpenAI). The core idea — keep a goal alive across turns and don't stop until
it's achieved — is theirs. The implementation here is independent and adapted
to Mesmer's architecture: goals start from what you already typed, not from a
command.

## When it kicks in

Auto-goal is for tasks where Mesmer should finish what you asked without you
having to say "keep going":

- "Fix every lint error in `src/` and verify `ruff check` passes"
- "Port feature X from repo Y, including tests, and get CI green"
- "Investigate why session IDs sometimes drift on mid-run compression and write up a report"
- "Build a small CLI to rename files by their EXIF dates, then test it against the photos/ folder"

The classifier labels messages that want a thing changed, produced, diagnosed,
or found as **task** — including complaints ("why is tdarr down", "the error
handling is spamming") — and messages that only want words ("what is X",
"list the commands") as **chat**. Chat does not start a goal. Tasks the agent
finishes in one turn simply finish; the goal matters when a reply stops short
of what you asked for.

## Quick start

Nothing to enable — just send the task:

```
You: why is tdarr down and can you get it back up

Mesmer: <starts diagnosing>

  ↻ Continuing toward goal

Mesmer: <applies the fix and checks that tdarr is serving>

  ✓ Goal achieved
```

What happened:

1. **Your message was classified** (`task`, confidence ≥ 0.6) off-path, at
   message arrival — it never delays the reply.
2. **At the end of the turn**, the goal is created from your own words. If you
   typed a `done when:` line you also get one `🎯 Done when: …` line repeating
   it; a typed `stop when:` rides the same line as a "stop and ask when"
   clause. No model adds conditions you did not write.
3. **The delivery check runs** against the turn that just finished. If nothing
   is finished, waiting for you, or running in the background, a continuation
   prompt re-enters the session automatically.
4. **It ends** with `✓ Goal achieved`, your own "stop", or a silent pause when
   Mesmer needs your answer or has already used its one follow-up turn.


Low-confidence decisions and `chat` never start a goal in that classification
pass. `unknown` is the fail-safe result when the classifier is unreachable.
Labels, confidence, and retrospective comparisons are always logged (see the
intent report below).

## Controlling the loop

| You say / do | What happens |
|---|---|
| a task-like message (no active goal) | Starts a goal in your own words, plus a `🎯 Done when:` line if you typed a completion condition. |
| a task-like message (goal active) | Appended to the active goal as an extra criterion. No second goal. Allows one more follow-up turn. |
| "yeah", "merge", "go ahead" (goal paused) | Resumes the paused goal and allows one more follow-up turn. No papercut. With nothing paused, it starts a goal from the approval. |
| "status?", "so u done?", "it didnt work" | **Chase.** Reopens a goal that finished or paused within the last 30 minutes and appends `user says not done: <message>`; with no recent or active goal, the chase starts nothing — the normal reply answers it. |
| "stop" | Pauses the active goal immediately and keeps the turn goal-free. |
| "just answer" (anywhere in the message) | Skips goal machinery for that turn entirely. |
| `done when: <condition>` (a line in your message) | Becomes the goal's completion condition verbatim. |
| `/subgoal <text>` | Append an extra criterion to the active goal. Does not allow another follow-up turn. |

Two safety rails:

- **Group threads.** Only the session owner (the first human who started the
  conversation) or an explicitly configured gateway operator may start or
  reopen a goal. Anyone can talk; DMs are unaffected.
- **A failed check never continues.** If the delivery check is unavailable,
  times out or answers in an unexpected shape, the goal pauses without a
  message and no other model is asked. Your next approval or chase reopens it.

`/goal` works only in the interactive CLI and is not listed in `/help`; its
judge, budget and wait barriers are unchanged. `/subgoal` is a registered
command everywhere.

## Completion contracts

A durable objective names **what done means, how to prove it, what not to
break, what's in scope, and when to stop**. Mesmer captures this as an optional
**completion contract** attached to the goal:

| Field | Meaning |
|---|---|
| `outcome` | The single end state that must be true when done. |
| `verification` | The specific test / command / artifact that *proves* the outcome. |
| `constraints` | What must not change or regress. |
| `boundaries` | Which files, dirs, tools, or systems are in scope. |
| `stop_when` | The condition under which Mesmer should stop and ask for input. |

When a contract is set, the **continuation prompt** tells the agent to target
the verification surface and respect the constraints. For `/goal`, the **judge
prompt** also decides `done` *only when the verification criterion is met with
concrete evidence* (a command result, file excerpt, test output) — not a loose
"looks done" claim.

An automatic goal's contract holds only what you typed. `/goal draft
<objective>` asks the `goal_judge` auxiliary model to write one for you. To set
one yourself, write `field: value` lines directly in the message:

```
Migrate auth to JWT
verify: pytest tests/auth passes
constraints: keep the /login response shape unchanged
boundaries: only touch services/auth and its tests
stop when: a DB schema migration is required
```

Recognized field prefixes (`verify:`, `verified by:`, `constraints:`,
`preserve:`, `boundaries:`, `scope:`, `stop when:`, `blocked:`, …) populate the
contract. A plain message with an incidental colon (`Fix bug: the parser drops
commas`) is **not** mangled — only known field prefixes are pulled out.
`outcome:` and `done when:` both fill the outcome; if you type both, both are
kept.

Contracts persist in `SessionDB.state_meta` alongside the goal, so they
survive `/resume`. Contracts and `/subgoal` criteria compose: subgoals fold
into the contract as extra criteria.

## Adding criteria mid-goal: `/subgoal`

While a goal is active you can append extra acceptance criteria with
`/subgoal <text>` without resetting the loop. Each call adds one numbered item
to the goal's subgoal list; the **continuation prompt** includes the original
goal plus an "Additional criteria the user added mid-loop" block. For `/goal`,
the **judge prompt** is rewritten too, so the goal isn't marked done until the
original objective **and** every subgoal are met. The delivery check reads your
messages rather than this list, so for an automatic goal prefer simply asking
for the extra work; auto-goal appends task messages the same way.

| Command | What it does |
|---|---|
| `/subgoal <text>` | Append a new criterion to the active goal. Requires an active goal. |
| `/subgoal` (no args) | Show the current numbered subgoal list. |
| `/subgoal remove <N>` | Remove the Nth subgoal (1-based). |
| `/subgoal clear` | Drop every subgoal but keep the original goal intact. |

## Waiting for delegated work

`/goal` waits only for asynchronous workers started for the current goal.
Workers from an earlier goal in the same session don't count. While waiting,
Mesmer skips quality gates and the check, spends no goal turns, and queues no
continuation. It evaluates once on the turn that handles the last result,
even if a worker failed or was cancelled.

Each worker has its own 30-minute inactivity limit. New output or other
signs of progress extend that worker's deadline; polling alone doesn't.
`/goal unwait` releases the current hold without cancelling the workers.
New delegations can still hold the goal.

## Parking on a background process (`/goal`)

An automatic goal needs no parking: while a job runs, the delivery check leaves
the goal active without continuing or polling, and the turn that handles the
job's result is checked normally. The rest of this section is about `/goal`.

Some goals are gated on something that takes minutes and runs on its own — CI
on a pushed PR, a long build, a test matrix, a deploy, a rate-limit cooldown.
Without help, the goal loop would re-poke the agent every turn into "is it
done yet?" busy-work while it waits.

**This is handled automatically.** When the judge runs, it sees the agent's
own live background processes (the `terminal(background=true)` registry
entries this session spawned — pid, session id, command, uptime, recent
output, and any `watch_patterns` / `notify_on_complete` trigger; processes
started by delegated subagents are not shown, so a fan-out parent is never
parked on a worker's poller) alongside the goal and the agent's response.
When the agent's progress is genuinely gated on one of them, the judge returns
a **`wait`** verdict instead of `continue`, and the loop **parks**: the next
turns are skipped (no judge call, no continuation, no turn consumed) until the
wait is satisfied — then it resumes normally with the result in hand. A
pid/session wait is capped at 30 minutes; a process that never exits (a
watcher, a forgotten poller) cannot park the goal indefinitely.

The judge picks the right kind of wait from the process's own signal:

- **`wait_on_session <id>`** — releases when the process's *own trigger*
  fires: it exits, **or** (if it was started with `watch_patterns`) its
  pattern matches. For a long-lived watcher / server / poller that signals
  **mid-run** and may never exit on its own.
- **`wait_on_pid <pid>`** — releases on process exit only.
- **`wait_for_seconds <n>`** — releases after a fixed delay.

You don't type anything for this — it's the judge's decision, made from the
process context the loop hands it. The barrier (pid- or time-based) is
persisted with the goal in `SessionDB.state_meta`, so it survives `/resume`.
If the PID is already dead when the barrier is set (or dies while parked), or
the time deadline passes, the wait is over — a stale barrier can never wedge
the loop. Saying "stop" also drops it.

**The goal then resumes by itself.** The terminal app checks while it is idle.
In a messaging chat the gateway checks about every 15 seconds and starts one
continuation turn in the goal's own chat or thread, under its own profile:

- If the finished process reports its result to the chat, that report is the
  turn that resumes the goal; no second one is started.
- If a turn is already running in the chat, the goal resumes after it.
- If delegated workers are still running, the goal waits for them instead.
- A wait that ends while the gateway is down is picked up once it is back.
- A goal you cleared, paused or replaced in the meantime is not resumed.

The gateway needs a Go toolchain once, to build the small helper that makes
this decision. Without one, a parked goal continues with your next message.

## Behavior details

### The delivery check (automatic goals)

After each turn, Mesmer sends one Jev Decisions request with your last three
messages and the assistant's final reply, and asks three questions. Each answer
is a probability; 0.5 or more counts as yes.

| Question | If yes |
|---|---|
| Was what the user requested finished? | The goal is done: `✓ Goal achieved`. |
| Is the assistant waiting for the user to answer, decide, approve or do something? | The goal pauses; an approval resumes it. |
| Is the remaining work already running in the background, such as a build, download, test run or another agent? | The goal stays active and Mesmer waits for the job's own result. |

The first yes in that order decides. If all three are no, Mesmer continues
**once**. That allowance belongs to your message: a new task, approval or chase
renews it, while job results, restarts and compaction do not. Once it is used,
the goal pauses without a message until you ask for more.

Only text you typed is sent as your messages. Job and delegation notices,
continuation prompts, restart notes, compaction summaries and other bots'
messages are left out. Messages are capped at 1,500 characters and the reply at
4,000, keeping the start and the end. If the check fails, Mesmer does not
continue and logs only the kind of error.

A failing quality gate proves the goal unfinished, so the questions are skipped;
the turn it forces comes out of the same allowance.

Automatic goals stored by an older version are recognised by the session they
belong to: goals in messaging sessions use the delivery check, goals in
interactive CLI sessions keep the judge.

### The judge (`/goal`)

After each eligible turn that passes the quality gates, Mesmer calls an auxiliary model with:

- The standing goal text
- The agent's most recent final response (last ~4 KB of text)
- A system prompt telling the judge to reply with strict one-line JSON:
  `{"verdict": "done" | "blocked" | "continue" | "wait", "reason":
  "<one-sentence rationale>"}` (wait verdicts add `wait_on_session` /
  `wait_on_pid` / `wait_for_seconds`; the legacy `{"done": <bool>, "reason":
  "..."}` shape is still accepted)

The judge is deliberately conservative: it marks a goal `done` only when the
response **explicitly** confirms the goal is complete, when the final
deliverable is clearly produced, and when there is **no obvious remaining next
step the user would clearly want**. Unfinished edges and explicitly in-scope
untried options require `continue` with the missing piece named in the reason.
A goal the agent explains is **unachievable** (impossible, out of scope, needs
user input) gets a `blocked` verdict instead — never `done`: the goal
**pauses** with the judge's reason (`🚫 Goal judged unachievable — paused`),
so you can re-state the goal or say "go ahead" to override rather than burning
budget or having an impossible task waved through as complete.

### Fail-open semantics, bounded (`/goal`)

If the judge errors once (network blip, malformed response, unavailable aux
client), Mesmer treats the verdict as `continue` — a broken judge never wedges
progress. Two failures **in a row** (parse or transport) auto-pause the goal
with a message pointing at the `auxiliary.goal_judge` config, and the turn
budget remains the real backstop.

### Turn budget (`/goal`)

Default is 20 continuation turns (`goals.max_turns` in `config.yaml`). When
the budget is hit, Mesmer auto-pauses:

```
⏸ Goal paused — 20/20 turns used. Send "go ahead" to keep going, or "stop" to end the goal.
```

Saying "go ahead" resets the counter to zero, so you can keep going in
measured chunks.

Exhausting the budget is also a completion barrier: even a `done` verdict on
the final allowed turn pauses instead of reporting the goal achieved.

### User messages always preempt

Any real message you send while a goal is active takes priority over the
continuation loop. On the CLI your message lands in `_pending_input` ahead of
the queued continuation; on the gateway it goes through the adapter FIFO the
same way. The check runs again after your turn — so if your message happens
to complete the goal, Mesmer notices and stops.

### Continuation replies do not quote the goal message (gateway)

A continuation prompt is not a reply to the message that set the goal, so on
platforms that quote a reply target, its progress bubbles and final
reply are posted to the chat/topic without quoting that original message. The
🎯 line is a normal outbound chat message too — never model context, never a
system-prompt change.

### Persistence

Goal state lives in `SessionDB.state_meta` keyed by `goal:<session_id>`. That
means `/resume` picks up right where you left off — a goal, close your laptop,
come back tomorrow, `/resume`, and the goal is still standing exactly as you
left it (active, paused, or done).

### Prompt cache

The continuation prompt is a plain user-role message appended to history. It
does **not** mutate the system prompt, swap toolsets, or touch the
conversation in any way that invalidates Mesmer's prompt cache. Running a
20-turn goal costs the same cache-wise as 20 turns of normal conversation.
Arrival classification happens off-path. Retrospective classification runs at
the post-turn boundary; neither pass adds anything to model context, and their
status lines are sent as non-conversational interim messages.

## Configuration

```yaml
goals:
  # Max continuation turns before a /goal auto-pauses. Default 20.
  max_turns: 20
  auto:
    enabled: true
    # Reclassify completed exchanges for the log and status line. Default true.
    retrospective:
      enabled: true
```

Automatic goals are on by default — there is no mode setting. A
`goals.auto.mode` key left over in a config.yaml from an older install is
ignored, not an error; you can delete it. To turn the automatic layer off for
one profile (for example a secondary profile served by the same multiplexed
gateway), set `goals.auto.enabled: false` in that profile's config.yaml:
nothing is classified and no goal starts automatically, while `/goal` still
works. Set `goals.auto.retrospective.enabled: false` to keep arrival-time
classification while disabling only the retrospective pass. Likewise
`display.jev_notices: false` stops that profile posting the `🔎 jev ...`
arrival-classification lines; retrospective `🔍 Retrospective Intent` statuses
remain visible while that pass is enabled. Each classification pass uses one
Jev Decisions POST to the litellm Jev endpoint (`jev-preview`, 8s timeout, one
retry, then fails closed as `unknown`). The classifier needs `LITELLM_API_KEY`
(a litellm virtual key) in `.env` or the platform's secret scope; without a
key, goals simply never start automatically, while the retrospective failure
status remains visible and auditable.
`jev-preview` is a moving alias: the latest preview when one exists, otherwise
the same model as `jev-latest`, so verdicts can shift without a Mesmer update.
Goal classification has no model setting; the Discord gates can be pinned to a
versioned ID with [`model`](/user-guide/messaging/discord#discordresponse_gate).
Internal/system events, bot-authored messages, blank messages, and slash
commands are skipped. The retrospective verdict is recorded and shown but never
applied: it does not start, change or reopen a goal.

Records are appended to `<HERMES_HOME>/goals/intent_shadow.jsonl`
(profile-aware) — the audit trail of what the loop acted on. The directory
and file use private
permissions (`0700`/`0600` where supported), and each stored message excerpt
is capped at 300 characters. Retrospective rows carry `phase: retrospective`,
the initial label/confidence, and whether the completed exchange changed the
verdict. Inspect counts and the newest examples per label
without making an LLM call:

```bash
hermes goals intent-report --since 7d
# Choose how many recent examples to print per label:
hermes goals intent-report --since 24h --examples 5
```

`--since` accepts positive durations in seconds, minutes, hours, days, or
weeks (`s`, `m`, `h`, `d`, `w`). Malformed or torn JSONL rows are skipped.

`chase` results also use the existing papercuts plugin to record
operator-visible friction, with fields including session id and goal-active
state. Only chases at or above the action confidence floor (the same `0.6`
minimum auto-goal actions require) open a papercut; lower-confidence chases
remain in the JSONL audit log only. Duplicate chase papercuts are suppressed per session for 30 minutes.
If papercuts is unavailable, logging continues without any user-visible
effect.

### Choosing the judge model (`/goal`)

The judge uses the `goal_judge` auxiliary task. By default it resolves to
your main model (see [Auxiliary Models](../configuration.md#auxiliary-models)).
The delivery check has no model setting; it uses the same Jev endpoint and key
as classification.
If you want to route the judge to a cheap fast model to keep costs down, add
an override:

```yaml
auxiliary:
  goal_judge:
    provider: openrouter
    model: google/gemini-3-flash-preview
```

The judge call is small (~200 output tokens) and runs once per turn, so a
cheap fast model is usually the right call.

## Example walkthrough

```
You: rename the photos in ./trip by their EXIF date and tell me if any have none

Mesmer: I've written a script that reads the EXIF dates. Next I'll run it on the folder.

  ↻ Continuing toward goal

Mesmer: [Continuing toward your standing goal]
  💻 python rename.py ./trip   (2.1s)
  Renamed 212 photos. Three have no EXIF date and kept their names: …

  ✓ Goal achieved

You: _
```

The first reply stopped before the work was done, wasn't waiting for you, and
had nothing running, so Mesmer continued once. Had it asked "overwrite the
originals?" instead, the goal would have paused until you answered.

## When the check gets it wrong

**It stopped but work remains.** Say so — "again, it didnt work" is a chase:
within 30 minutes it reopens the goal, appends `user says not done: …` and
allows one more follow-up turn, so the work is picked back up instead of
starting over.

**It continued although the work was done.** That costs at most one extra turn
per message. Say "stop" to end it sooner.

## Attribution

The standing-goal loop is Mesmer's take on the **Ralph loop** pattern. The
user-facing design — keep a goal alive across turns, don't stop until it's
achieved — was popularised and shipped in
[Codex CLI 0.128.0](https://github.com/openai/codex) by Eric Traut on OpenAI's
Codex team. Our implementation is independent (central `CommandDef` registry,
`SessionDB.state_meta` persistence, auxiliary-client judge, Jev intent
classification, adapter-FIFO continuation on the gateway side) but the idea is
theirs. Credit where credit's due.
