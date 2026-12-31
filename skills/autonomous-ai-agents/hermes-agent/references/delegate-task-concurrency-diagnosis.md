# delegate_agent: diagnosing "my batch was capped"

Hermes does not cap how many delegations run. Every task of a `tasks` array
and every `delegate_agent` call of a turn starts at once, whatever else is
running. When fewer subagents ran than the user asked for, look for one of
these causes.

## What can still reduce a fan-out

1. **The model sent fewer tasks.** The usual cause. Count the entries in the
   `tasks` array of the actual tool call in the session transcript.
2. **A finite one-shot run** (`hermes chat -q`, `--oneshot`).
   `delegation.oneshot_max_children` limits the total subagents such a run may
   spawn; 0 = unlimited. The tool result says so when it applies.
3. **Nesting depth.** `delegation.max_spawn_depth` refuses a delegation from a
   child that is already at the limit.
4. **Duplicate calls.** Identical `delegate_agent` calls in one turn are
   merged into one.

## Why models self-limit batches

Reasoning models routinely trim a 13- or 15-task batch to a "rounder" number
(5, 8, 10) when their reasoning says the coordination cost outweighs the
parallelism, then narrate the choice as "the runtime caps at 9". That is not
true; say so to the user.

## How to force N parallel children

Tell the model explicitly in the prompt:

> "Send all 13 tasks in **one** `delegate_agent` call with a `tasks` array
> of 13 items. Do not split into multiple calls. The runtime runs them all
> at once."
