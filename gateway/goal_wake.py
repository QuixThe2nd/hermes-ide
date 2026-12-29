"""Resumes parked goals whose wait has ended, in the chat they belong to.

``_loop_wakeup_watcher`` calls :func:`wake_ended_goals` on every pass, in the scope of each served
profile's store. ``internal/goalwake`` decides; this module gathers its facts and starts the turn.
The goal stays parked until that turn's agent run starts, and only one caller can end the wait, so a
refused turn loses nothing and an overlapping gateway cannot resume the same goal twice.
"""
import contextvars
import dataclasses
import logging
import os
import time
from typing import Any, Dict, List, Optional

from gateway import status
from gateway.gobuild import HelperBinary, ask
from gateway.overlap_registry import _home_key, read_live_rows
from gateway.overlap_restart import can_dispatch_cron, overlap_predecessor_pid
from gateway.platforms.event import ProcessingOutcome
from gateway.session_identity import replace_source
from gateway.wake import adapter_supports_push, admit_internal_event
from hermes_cli.goals import (
    _MAX_BARRIER_WAIT_S, GoalManager, GoalState, _live_delegation_progress, _pid_alive, list_parked_goals, replace_goal)
from hermes_constants import get_process_hermes_home

logger = logging.getLogger("gateway.run")

_HELPER = HelperBinary(
    module="goalwake", build_target="./cmd/goalwake", cache_dir="goalwake", binary_stem="goalwake",
    sources=("goalwake.go", "barrier.go", "gateways.go", "turn.go", "cmd/goalwake/main.go", "../workstart/goal_hold.go"),
    label="goal wake helper",
    failure_hint="parked goals wait for the next message until a Go toolchain is available",
)


@dataclasses.dataclass
class _Wait:
    """A parked goal and its chat. As the replay completion of the turn that resumes the goal, it
    ends the wait when the agent run starts, or refuses the run if the goal has changed since."""
    session_id: str
    row: str
    state: GoalState  # as stored in ``row``, later with the wait that replaces the stored one
    key: str
    source: Any
    adapter: Any
    memory: Dict[str, float]
    # The agent thread settles outside the profile scope.
    scope: contextvars.Context = dataclasses.field(default_factory=contextvars.copy_context)
    turn: Optional[dict] = None
    needs_turn = True

    def busy(self, runner) -> bool:
        return self.key in runner._running_agents or self.key in self.adapter._active_sessions

    def _swap(self, seen: str, state: GoalState) -> bool:
        try:
            return self.scope.run(replace_goal, self.session_id, seen, state)
        except Exception:
            logger.warning("goal wake: could not store the goal of %s", self.session_id, exc_info=True)
            return False

    def __call__(self, outcome: ProcessingOutcome) -> bool:
        if outcome is ProcessingOutcome.SUCCESS and self._swap(self.row, self.state):
            return True
        self.memory["refused_at"] = time.time()
        return False

    def restore(self) -> None:
        self._swap(self.state.to_json(), GoalState.from_json(self.row, session_id=self.session_id))
        self.memory["refused_at"] = time.time()


async def _parked_goals(runner, profile: str) -> List[_Wait]:
    """The parked goals whose chat this gateway answers; not those of a CLI, stale or foreign session."""
    memories = runner.__dict__.setdefault("_goal_wake_memory", {})
    seen, memories[profile] = memories.get(profile, {}), {}
    waits = []
    for session_id, row, state in await runner._run_in_executor_with_context(list_parked_goals):
        entry = await runner.async_session_store.lookup_by_session_id(session_id)
        if entry is None or entry.origin is None or entry.suspended:
            continue
        source = replace_source(runner._restored_source(entry), message_id=None)
        adapter = runner._delivery_adapter_for(source)
        owner = source.profile or runner._primary_profile_name or "default"
        if owner == profile and adapter is not None and adapter_supports_push(adapter):
            this_wait = (session_id, state.waiting_since)
            memory = memories[profile][this_wait] = seen.get(this_wait, {})
            waits.append(_Wait(session_id, row, state, entry.session_key, source, adapter, memory))
    return waits


def _processes(runner) -> List[dict]:
    """This gateway's background processes, each with what became of its result."""
    from tools.process_registry import process_registry

    processes = process_registry.list_sessions()
    for process in processes:
        sid = process["session_id"]
        started_at = getattr(process_registry.get(sid), "started_at", None)  # the listing formats it
        identity = runner._completion_delivery_identity(
            {"type": "completion", "session_id": sid, "started_at": started_at})
        process["result_read"] = process_registry.is_completion_consumed(sid)
        process["result_delivered"] = identity in runner._completion_deliveries_delivered
    return processes


def _gateways() -> dict:
    """The gateway processes around this one. An older one keeps its background processes until it has drained."""
    successors, predecessor = read_live_rows(), overlap_predecessor_pid() or 0
    named = {predecessor, *(row["predecessor_pid"] for row in successors)} - {0}
    return {"me": os.getpid(), "home": _home_key(get_process_hermes_home()), "predecessor": predecessor,
            "recorded": status.get_running_pid(cleanup_stale=False) or 0, "successors": successors,
            "confirmed": [pid for pid in named if status._looks_like_gateway_process(pid)]}


def _decide(runner, waits: List[_Wait]) -> List[_Wait]:
    """Ask the helper about every goal, park those whose workers still run, return those to resume."""
    from tools.process_registry import process_registry

    binary = _HELPER.get() if waits else None
    if binary is None:
        return []
    queued = [evt.get("session_key") for evt in list(process_registry.completion_queue.queue)]
    goals = [{"key": wait.key, "busy": wait.busy(runner), "stored": dataclasses.asdict(wait.state),
              "pid_alive": _pid_alive(wait.state.waiting_on_pid), "memory": wait.memory,
              "workers": _live_delegation_progress(wait.session_id, wait.state)} for wait in waits]
    answers = ask(binary, {"now": time.time(), "max_hold_seconds": _MAX_BARRIER_WAIT_S,
                           "gateways": _gateways(), "queued": queued,
                           "processes": _processes(runner), "goals": goals})["goals"]
    for wait, answer in zip(waits, answers):
        logger.debug("goal wake: %s: %s (%s)", wait.session_id, answer["action"], answer["reason"])
        wait.memory.update(answer["memory"])
        wait.state = dataclasses.replace(wait.state, **answer.get("next", {}))
        if answer["action"] == "park":
            replace_goal(wait.session_id, wait.row, wait.state)
        elif answer["action"] == "wake":
            wait.turn = answer["turn"]
    return [wait for wait, answer in zip(waits, answers) if answer["action"] == "wake"]


async def _start_turn(runner, wait: _Wait) -> None:
    manager = await runner._run_in_executor_with_context(GoalManager, wait.session_id)
    prompt = manager.next_continuation_prompt()
    if not prompt or wait.busy(runner):
        return
    event = runner._synthetic_prompt_event(wait.source, prompt, internal=True)
    event.message_id = await runner.async_session_store.get_session_metadata(wait.key, "_last_user_message_id", None)
    event.metadata = {"gateway_session_key": wait.key, "gateway_session_id": wait.session_id,
                      "gateway_session_strict": True}
    event._gateway_turn_plan = wait.turn
    event._gateway_replay_completion = wait
    logger.info("goal wake: resuming the goal of %s in %s", wait.session_id, wait.key)
    try:
        await admit_internal_event(wait.adapter, event)
    except Exception as exc:  # one chat must not keep the goals behind it waiting
        logger.warning("goal wake: %s did not take the turn of %s: %s", wait.key, wait.session_id, exc)
        wait(ProcessingOutcome.DEFERRED)


async def wake_ended_goals(runner, profile: Optional[str]) -> None:
    """One pass over the store in scope. Never raises: the caller has other stores and loops to serve."""
    if not can_dispatch_cron(runner):
        return  # draining, or a successor that does not answer the chats yet
    try:
        waits = await _parked_goals(runner, profile or runner._primary_profile_name or "default")
        for wait in await runner._run_in_executor_with_context(_decide, runner, waits):
            await _start_turn(runner, wait)
    except Exception:
        logger.warning("goal wake failed for profile %s; the next pass tries again", profile, exc_info=True)
