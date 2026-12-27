"""Generic adapter hooks for an overlapping gateway restart.

A transport that can keep two gateway generations attached opts in through the
adapter methods below.  The runner stays transport-agnostic: shared transport
hubs implement this capability without changing the agent loop.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import time
from typing import Any, Awaitable, Callable, NamedTuple, Optional

logger = logging.getLogger(__name__)

OVERLAP_SUCCESSOR_ENV = "HERMES_OVERLAP_SUCCESSOR"
OVERLAP_PREDECESSOR_PID_ENV = "HERMES_OVERLAP_PREDECESSOR_PID"
# What a spawner passes on about the older generations: JSON [[pid, start time], ...], nearest first.
OVERLAP_ANCESTORS_ENV = "HERMES_OVERLAP_ANCESTORS"
GATEWAY_CLAIM_SUCCESSOR_PENDING = "successor-pending"
SUCCESSOR_WATCH_POLL_SECONDS = 2.0
SUCCESSOR_RESPAWN_BACKOFF_SECONDS = (1.0, 2.0, 5.0, 10.0, 30.0)
# Hub-capable adapters expose their own attach timeout; this is the fallback
# for adapters that do not.
DEFAULT_OVERLAP_SUCCESSOR_ATTACH_TIMEOUT_SECONDS = 300.0


# The launch markers are popped from os.environ right after the PID claim (so
# tool children never inherit them), but the hub attach that proves this
# process is an attested successor happens later, when adapters connect.
# Ancestry anchor for this process's spawn; outlives the claim (attach may
# happen after it) and never leaves the process.
_pending_predecessor_pid: Optional[int] = None
# The older generations of this process's line as its spawner passed them on. A hub that is replaced
# before it records the spawn has no row to answer from, so this is what holds shared adapters back then.
_launch_ancestors: tuple[tuple[int, int], ...] = ()


def remember_pending_predecessor(pid: Optional[int]) -> None:
    global _pending_predecessor_pid
    _pending_predecessor_pid = pid if pid and pid > 0 else None


def remember_launch_ancestors() -> None:
    """Take the lineage marker over from the environment, so that no tool child inherits it."""
    from gateway.overlap_registry import _parse_ancestors

    global _launch_ancestors
    _launch_ancestors = _parse_ancestors(json.loads(os.environ.pop(OVERLAP_ANCESTORS_ENV, "[]")))


def lineage_for_successor() -> list[tuple[int, int]]:
    """This process and the older generations of its line that still run, nearest first."""
    from gateway.overlap_registry import _live_ancestors
    from gateway.status import get_process_start_time

    running = set(_live_ancestors(_launch_ancestors))
    start = get_process_start_time(os.getpid())
    return [*([(os.getpid(), start)] if start else []),
            *(entry for entry in _launch_ancestors if entry[0] in running)]


def forget_pending_predecessor() -> None:
    """Reset the anchor (test isolation; production keeps ancestry forever)."""
    global _launch_ancestors
    _launch_ancestors = ()
    remember_pending_predecessor(None)


def overlap_predecessor_pid() -> Optional[int]:
    """Return the expected predecessor for a hub-spawned successor, else None."""
    if os.environ.get(OVERLAP_SUCCESSOR_ENV) != "1":
        return _pending_predecessor_pid
    try:
        pid = int(os.environ.get(OVERLAP_PREDECESSOR_PID_ENV, ""))
    except ValueError:
        return None
    return pid if pid > 0 else None


def overlap_attachment() -> dict[str, Any]:
    """Identify this process to the hub; the hub still must have spawned it."""
    from gateway.status import get_process_start_time
    from hermes_constants import get_process_hermes_home

    payload: dict[str, Any] = {
        "gateway_pid": os.getpid(),
        "gateway_start_time": get_process_start_time(os.getpid()),
        "gateway_home": str(get_process_hermes_home()),
    }
    predecessor = overlap_predecessor_pid()
    if predecessor is not None:
        payload["overlap_predecessor_pid"] = predecessor
    return payload


# Go twin: internal/restartplan/held_adapters.go (contract rows in its testdata).
def hold_adapter_at_start(
    *, hub_capable: bool, claim_pending: bool, launched_as_successor: bool, running: bool,
) -> bool:
    """Must an adapter wait for the handover instead of connecting now?

    A predecessor frees the gateway lock when its drain starts and keeps its platform
    locks until it exits. So a successor that owns the lock from boot still waits, until
    it is running and the generation array can answer.
    """
    return not hub_capable and (claim_pending or (launched_as_successor and not running))


def retry_failed_connect(
    *, adapter_retryable: bool, lock_conflict: bool, after_handover: bool,
) -> bool:
    """Queue a failed first connect for reconnect? False parks it until someone acts.

    At a cold start the lock holder is another gateway with the same credential, and
    retrying would leave this one alive and deaf (#83183). After a handover it is most
    likely an older generation that has not finished exiting.
    """
    return adapter_retryable and (after_handover or not lock_conflict)


def defer_adapter_until_authoritative(runner: Any, adapter: Any) -> bool:
    """Only transports with a shared, multi-generation hub may connect early."""
    return hold_adapter_at_start(
        hub_capable=getattr(adapter, "supports_overlap_restart", False) is True,
        claim_pending=bool(getattr(runner, "_overlap_successor_pending", False)),
        launched_as_successor=_after_handover(runner),
        running=getattr(runner, "_running", False) is True,
    )


def failed_connect_is_retryable(runner: Any, adapter: Any) -> bool:
    from gateway.restart import is_global_startup_conflict

    return retry_failed_connect(
        adapter_retryable=bool(getattr(adapter, "fatal_error_retryable", True)),
        lock_conflict=is_global_startup_conflict(getattr(adapter, "fatal_error_code", None)),
        after_handover=_after_handover(runner),
    )


def _after_handover(runner: Any) -> bool:
    return getattr(runner, "_launched_as_overlap_successor", False) is True


def _overlap_holder_pid(session_id: str) -> Optional[int]:
    from hermes_cli.active_sessions import active_session_registry_snapshot

    for entry in active_session_registry_snapshot() or []:
        if str(entry.get("session_id") or "") != session_id:
            continue
        try:
            pid = int(entry.get("pid") or -1)
        except (TypeError, ValueError):
            return None
        return pid if pid > 0 else None
    return None


def _runner_predecessor_pid(runner: Any) -> int:
    try:
        predecessor = int(getattr(runner, "_overlap_predecessor_pid", None) or 0)
    except (TypeError, ValueError):
        predecessor = 0
    if predecessor <= 0:
        predecessor = overlap_predecessor_pid() or 0
    return predecessor


def overlap_successor_readiness(runner: Any) -> str:
    """Hub-attested readiness of this predecessor's spawned restart successor.

    ``ready`` — a hub adapter confirmed the successor generation attached (the
    same ack that gates real event handoff in ``admits_owned_work_while_draining``);
    ``spawned`` — a successor PID is recorded but no hub has attested it yet;
    ``none`` — no successor PID is recorded. Never raises: identity surfaces
    consuming this must stay honest, not fail.
    """
    try:
        pid = int(getattr(runner, "_overlap_restart_successor_pid", 0) or 0)
    except (TypeError, ValueError):
        return "none"
    if pid <= 0:
        return "none"
    try:
        for adapter in _iter_adapters(runner):
            if (
                getattr(adapter, "supports_overlap_restart", False) is True
                and getattr(adapter, "_overlap_successor_ready", False) is True
            ):
                return "ready"
    except Exception:
        return "spawned"
    return "spawned"


def drop_inbound_session_refusal_during_overlap(
    runner: Any, refusal: Any, session_id: str = "",
) -> bool:
    """During overlap handoff the predecessor still holds the cross-process lease.

    The occupancy copy is for a real second writer (CLI vs gateway), not the
    same bot's successor process waiting on ``claim_authority_when_lock_frees``.
    Silence only when the live holder is that known predecessor.
    """
    if not getattr(runner, "_overlap_successor_pending", False):
        return False
    from hermes_cli.active_sessions import SESSION_NOT_OWNED

    if getattr(refusal, "reason", None) != SESSION_NOT_OWNED:
        return False
    predecessor = _runner_predecessor_pid(runner)
    if predecessor <= 0 or not session_id:
        return False
    return _overlap_holder_pid(session_id) == predecessor


def defer_primary_adapter(runner: Any, pending: tuple) -> None:
    deferred = getattr(runner, "_overlap_deferred_primary_adapters", None)
    if deferred is None:
        deferred = runner._overlap_deferred_primary_adapters = []
    deferred.append(pending)
    platform = pending[0]
    logger.info(
        "%s deferred until the predecessor releases authority and this "
        "successor claims the gateway lock",
        platform.value,
    )


def defer_secondary_adapter(runner: Any, profile_name: str, platform: Any) -> None:
    runner._overlap_deferred_secondary_adapters = True
    logger.info(
        "%s deferred for profile '%s' until no older gateway may still hold "
        "its shared credential lock",
        platform.value, profile_name,
    )


# Go twin: internal/restartplan/held_adapters.go (contract rows in its testdata).
HELD_ADAPTER_CONNECT = "connect"  # serving: connect held adapters
HELD_ADAPTER_HOLD = "hold"        # draining: keep them for a rollback
HELD_ADAPTER_DROP = "drop"        # stopping: nothing will connect them
HELD_CONNECT_NOT_STARTED = "not_started"
HELD_CONNECT_FINISHED = "finished"
HELD_CONNECT_INTERRUPTED = "interrupted"
_HELD_CONNECT_POLL_SECONDS = 0.05


class HeldAdapterSettlement(NamedTuple):
    publish: bool     # hand the outcome to the ordinary connect bookkeeping
    tear_down: bool   # disconnect: it is not registered, so stop() cannot find it
    hold_again: bool  # a later pass connects this platform


def resolve_held_adapter_action(
    *, restart_requested: bool, draining: bool, shutting_down: bool,
) -> str:
    """May held-back adapters connect? No answer means "stop the gateway"."""
    if shutting_down:
        return HELD_ADAPTER_DROP
    return HELD_ADAPTER_HOLD if restart_requested or draining else HELD_ADAPTER_CONNECT


def settle_held_adapter(action: str, connect_state: str) -> HeldAdapterSettlement:
    """What becomes of a held adapter, given the action in force once its connect settled."""
    publish = action == HELD_ADAPTER_CONNECT and connect_state == HELD_CONNECT_FINISHED
    return HeldAdapterSettlement(
        publish=publish,
        tear_down=not publish and connect_state != HELD_CONNECT_NOT_STARTED,
        hold_again=not publish and action != HELD_ADAPTER_DROP,
    )


def held_adapter_action(runner: Any) -> str:
    return resolve_held_adapter_action(
        restart_requested=bool(getattr(runner, "_restart_requested", False)),
        draining=bool(getattr(runner, "_draining", False)),
        shutting_down=(_shutdown_requested(runner)
                       or getattr(runner, "_stop_task", None) is not None),
    )


def publish_claimed_status(runner: Any) -> None:
    """Replace the predecessor's ``handoff`` stamp with this generation's own state.

    A predecessor stamps ``handoff`` before it frees the lock and PID file, so the
    claim always comes after the stamp, even when this process had already written
    ``running``. The state is read from the runner because both processes were
    writing the record until now. Startup and stop publish their own states, so
    nothing is written before the one ends or after the other begins. A generation
    that has itself released the record stays muted by ``gateway.status``.
    """
    action = held_adapter_action(runner)
    if not runner._running or action == HELD_ADAPTER_DROP:
        return
    draining = action == HELD_ADAPTER_HOLD or getattr(runner, "_external_drain_active", False)
    runner._update_runtime_status("draining" if draining else runner._serving_state())


async def connect_unless_draining(runner: Any, adapter: Any, platform: Any) -> Optional[bool]:
    """Connect one adapter; None when a drain or shutdown interrupted it.

    After None the connect is no longer running and the caller owns the
    teardown, including when it succeeded in the same instant the drain began.
    """
    connect = asyncio.ensure_future(
        runner._connect_initial_adapter_with_timeout(adapter, platform))
    try:
        while held_adapter_action(runner) == HELD_ADAPTER_CONNECT:
            if connect.done():
                return bool(connect.result())
            await asyncio.wait({connect}, timeout=_HELD_CONNECT_POLL_SECONDS)
    finally:
        if not connect.done():
            connect.cancel()
            await asyncio.wait({connect})
    if not connect.cancelled() and connect.exception() is not None:
        logger.info("%s failed to connect as the gateway began draining: %s",
                    platform.value, connect.exception())
    return None


def hold_secondary_adapter(runner: Any, profile_name: str, platform: Any) -> None:
    """Keep a profile's platform for after a drain; a stopping gateway forgets it."""
    if held_adapter_action(runner) == HELD_ADAPTER_DROP:
        return
    runner._overlap_deferred_secondary_adapters = True
    logger.info("%s held back for profile '%s': this gateway is draining",
                platform.value, profile_name)
    _ensure_held_adapter_watch(runner)


def _holds_adapters(runner: Any) -> bool:
    return bool(getattr(runner, "_overlap_deferred_primary_adapters", None)
                or getattr(runner, "_overlap_deferred_secondary_adapters", False))


def _ensure_held_adapter_watch(runner: Any) -> None:
    if getattr(runner, "_overlap_shared_adapter_watch_task", None) is None:
        runner._overlap_shared_adapter_watch_task = asyncio.create_task(
            watch_deferred_shared_adapters(runner),
            name="overlap-shared-adapter-watch",
        )


async def _connect_held_adapters(runner: Any) -> None:
    """Connect the held-back adapters that may connect now; the rest stay held."""
    if not _holds_adapters(runner) or held_adapter_action(runner) != HELD_ADAPTER_CONNECT:
        return
    array = await generation_array_for_runner(runner)
    may_shared = array.may_start_shared_adapters(os.getpid())
    start_now: list = []
    held: list = []
    for entry in getattr(runner, "_overlap_deferred_primary_adapters", None) or ():
        (start_now if may_shared or getattr(entry[2], "owns_singleton_listener", False)
         else held).append(entry)
    runner._overlap_deferred_primary_adapters = held
    if start_now:
        raw = await runner._start_connect_pending(start_now)
        if raw:
            retryable: list[str] = []
            nonretryable: list[str] = []
            await runner._start_aggregate_connect_results(raw, retryable, nonretryable)
            for message in (*retryable, *nonretryable):
                logger.error("Deferred platform startup after overlap handoff: %s", message)
    if may_shared and getattr(runner, "_overlap_deferred_secondary_adapters", False):
        runner._overlap_deferred_secondary_adapters = False
        try:
            await runner._start_secondary_profile_adapters()
        except Exception:
            # The claim answers a raise with stop(), which only the restart's
            # own wait for active work may do once a drain has begun.
            if held_adapter_action(runner) == HELD_ADAPTER_CONNECT:
                raise
            logger.exception("Held-back profile adapters failed to start during a drain")
            runner._overlap_deferred_secondary_adapters = True


async def feed_watchdog_during_successor_boot(runner: Any) -> None:
    """Start an overlap successor's watchdog pings before its long boot work.

    The predecessor can hand MAINPID over at any moment of that work, and
    from then on systemd hears only this process. ``_launched_as_overlap_successor``
    decides, not ``_overlap_successor_pending``: a predecessor frees the lock
    when its drain starts, so its successor may own the lock before booting
    and still be handed MAINPID in the middle of it. READY=1 stays with
    ``_start_systemd_watchdog`` (Go twin: ResolveFeedStart).
    """
    if not runner._launched_as_overlap_successor or runner.config.systemd_watchdog_seconds <= 0:
        return
    if runner._start_watchdog_feed(booting=True):
        await asyncio.sleep(0)  # let the first ping out before boot work can hold the loop


async def start_deferred_adapters(runner: Any) -> None:
    """Start adapters held back during the non-authoritative overlap window.

    Called at claim. Singleton listeners (api_server, webhook, whatsapp_cloud —
    ``owns_singleton_listener``) start immediately: every draining
    predecessor stopped its listener at authority release, so the ports are
    ours. Shared-credential transports (Telegram, Feishu, … — no hub) start
    only once no older live gateway of this home may still hold their platform
    locks. Whatever may not start yet, or not while this gateway is itself
    draining, stays held and ``watch_deferred_shared_adapters`` finishes it.
    """
    await _connect_held_adapters(runner)
    if _holds_adapters(runner):
        _ensure_held_adapter_watch(runner)


async def watch_deferred_shared_adapters(
    runner: Any, *, poll_seconds: float = 2.0,
) -> None:
    """Connect held adapters once every older gateway exited and no drain is in progress."""
    runner._overlap_shared_adapter_watch_task = asyncio.current_task()
    try:
        while _holds_adapters(runner) and held_adapter_action(runner) != HELD_ADAPTER_DROP:
            await asyncio.sleep(poll_seconds)
            await _connect_held_adapters(runner)
    finally:
        runner._overlap_shared_adapter_watch_task = None


def _shutdown_requested(runner: Any) -> bool:
    event = getattr(runner, "_shutdown_event", None)
    return bool(event is not None and event.is_set())


def _hub_client_adapter(runner: Any) -> Optional[Any]:
    """First hub-attached adapter that can issue raw hub RPCs, else None."""
    for adapter in _iter_adapters(runner):
        if getattr(adapter, "supports_overlap_restart", False) is not True:
            continue
        if callable(getattr(adapter, "_call", None)) and getattr(adapter, "_running", False) is True:
            return adapter
    return None


async def _generation_snapshot_rows(runner: Any) -> list:
    """Live successor-registry rows from the transport hub.

    An unreachable hub is not an empty registry: older gateways may still run,
    and shared adapters must keep waiting for them. The hub's mirror file
    answers then, under the same fingerprint rule.
    """
    adapter = _hub_client_adapter(runner)
    if adapter is not None:
        try:
            result = await adapter._call("overlap_successors", {})
            rows = (result or {}).get("successors")
            return list(rows) if isinstance(rows, list) else []
        except Exception:
            logger.debug("Hub generation snapshot failed; reading its mirror file", exc_info=True)
    from gateway.overlap_registry import read_live_rows
    return read_live_rows()


def _own_home() -> str:
    from gateway.overlap_registry import _home_key
    from hermes_constants import get_process_hermes_home
    return _home_key(get_process_hermes_home())


def _own_generation_array(rows: list, *, predecessor: int, draining: bool = False):
    """The generation array of this process over the hub's *rows*."""
    from gateway.generations import array_from_registry
    from gateway.overlap_registry import _live_ancestors
    from gateway.status import get_process_start_time
    return array_from_registry(
        rows, me_pid=os.getpid(),
        me_start_time=get_process_start_time(os.getpid()) or 0,
        me_predecessor=predecessor,
        me_ancestors=_live_ancestors(_launch_ancestors),
        me_draining=draining,
        me_home=_own_home(),
    )


async def generation_array_for_runner(runner: Any):
    """Generation-array snapshot for this process (see gateway/generations.py)."""
    # ``_runner_predecessor_pid`` keeps the env fallback for successors whose
    # launch markers were popped after boot; the runner attr anchors ancestry
    # even when neither the hub nor its mirror file has a row for us.
    return _own_generation_array(
        await _generation_snapshot_rows(runner),
        predecessor=_runner_predecessor_pid(runner),
        draining=bool(getattr(runner, "_draining", False)),
    )

async def forward_restart_to_newest(
    runner: Any, *, restart_hub: bool = False,
    requester: Optional[dict] = None,
) -> Optional[dict]:
    """Forward a restart request to the newest live generation via the hub.

    Only an ATTACHED target can receive a hub control; a newest generation
    still starting is served by its own claim path and a forward to it would
    fail. Returns the target's restart ACK, or None when no attached newer
    generation exists / the hub could not deliver — the caller then proceeds
    with its own restart decision (never a dropped request).
    """
    from gateway.restart import _restart_notify_payload

    array = await generation_array_for_runner(runner)
    target = array.newest_live_other(os.getpid())
    if target is None or not target.attached:
        return None
    payload = requester
    if payload is None:
        source = getattr(runner, "_restart_command_source", None)
        if source is not None:
            payload = _restart_notify_payload(source, getattr(source, "message_id", None))
    for adapter in _iter_adapters(runner):
        if getattr(adapter, "supports_overlap_restart", False) is not True:
            continue
        if getattr(adapter, "_running", False) is not True:
            continue
        forward = getattr(adapter, "forward_restart_to_newest", None)
        if not callable(forward):
            continue
        result = await forward(restart_hub=restart_hub, requester=payload)
        if result is None:
            continue
        ack_status = str(result.get("status") or "restarting")
        logger.info(
            "Restart request forwarded to newest generation PID %d (ack: %s)",
            target.pid, ack_status,
        )
        # "forwarded" is the caller-facing status: the newest generation
        # took the request and spawns its own successor. Its internal ack
        # (restarting / already_in_progress) stays in the log line above.
        return {
            "status": "forwarded",
            "forwarded_to": target.pid,
            "active_agents": result.get("active_agents"),
            "via_service": result.get("via_service"),
        }
    return None


def newest_live_other_pid() -> Optional[int]:
    """Newest live generation other than this process (sync; hub mirror file read).

    Teardown paths (planned-exit resolution, systemd handover) run after the
    event loop's RPC surface is gone; the mirror file keeps the same
    fingerprint-verified liveness as the hub's live answer. None means "no
    newer generation provably lives" — callers fall back to their own
    successor evidence.
    """
    from gateway.overlap_registry import read_live_rows

    rows = read_live_rows()
    if not rows:
        return None
    array = _own_generation_array(rows, predecessor=overlap_predecessor_pid() or 0)
    target = array.newest_live_other(os.getpid())
    return target.pid if target is not None else None

async def claim_authority_when_lock_frees(
    runner: Any,
    predecessor_pid: int,
    on_authoritative: Callable[[], Awaitable[None]],
    *,
    poll_seconds: float = 0.2,
) -> bool:
    """Claim the runtime lock/PID as soon as authority frees — not when the
    predecessor process exits.

    Predecessors release the lock, PID file and runtime-status authority at
    drain START (``release_authority``), so the newest generation claims while
    every older generation is still finishing its own in-flight sessions.
    Arbitration is generation-array-aware: a generation superseded while it
    was waiting (its own successor already spawned) never claims, and a live
    gateway outside the ancestry never loses its authority to us.
    """
    while not _shutdown_requested(runner):
        array = await generation_array_for_runner(runner)
        if array.may_claim_authority(os.getpid()):
            ancestors = set(array.ancestors_of(os.getpid()))
            if predecessor_pid:
                # Env predecessor anchors the chain when the registry is
                # unreachable; harmless when it is already in the walk.
                ancestors.add(int(predecessor_pid))
            # Pre-array predecessors hold the lock/PID file until they EXIT;
            # array predecessors release at drain start. Either way, claim
            # only once no ancestor still physically holds either artifact.
            if not any(p > 0 and _authority_still_held(p) for p in ancestors):
                claim = await _try_claim(runner, ancestors, on_authoritative)
                if claim is not None:
                    return claim
        await asyncio.sleep(poll_seconds)
    return False


def _authority_still_held(pid: int) -> bool:
    """True while pid still owns the runtime lock or the PID file.

    The lock RECORD alone is not authority: ``release_gateway_runtime_lock()``
    drops the flock but leaves the lock file's JSON naming the releaser, so a
    released (still-draining) predecessor's stale record would spin the claim
    loop forever. The record counts only while the flock is actually held.
    """
    from gateway.status import (
        _pid_from_record, _read_gateway_lock_record, _read_pid_record,
        get_running_pid, is_gateway_runtime_lock_active,
    )

    if get_running_pid() == pid:
        return True
    if _pid_from_record(_read_pid_record()) == pid:
        return True
    return (
        _pid_from_record(_read_gateway_lock_record()) == pid
        and is_gateway_runtime_lock_active()
    )


async def _try_claim(runner: Any, ancestors: set,
                     on_authoritative: Callable[[], Awaitable[None]]) -> Optional[bool]:
    """One claim attempt; True won, False lost cleanly, None retry."""
    # Late import: run.py owns the single normal claim path and imports this module.
    from gateway.run import _start_gateway_claim_pid_file

    try:
        claim = _start_gateway_claim_pid_file(
            int(getattr(runner, "_overlap_predecessor_pid", 0) or 0) or None,
            ancestors=sorted(ancestors),
        )
    except Exception:
        logger.exception("Overlap successor's deferred gateway lock/PID claim failed; exiting")
        runner._exit_with_failure = True
        runner._exit_reason = "Overlap successor could not complete the gateway lock/PID claim; exiting"
        stop = getattr(runner, "stop", None)
        if callable(stop):
            result = stop()
            if inspect.isawaitable(result):
                await result
        return False
    if claim is True:
        runner._overlap_successor_pending = False
        # Keep the predecessor anchor: a claim that raced ahead of the hub
        # attach still needs it in ``overlap_attachment()`` (the env markers
        # are already popped here), or this successor registers as a
        # "starting" row forever and older generations refuse to forward to
        # it. The anchor is ancestry, not one-shot launch state.
        logger.warning(
            "Gateway authority claimed by PID %d (generation array: predecessors draining)",
            os.getpid(),
        )
        try:
            await on_authoritative()
        except Exception:
            logger.exception("Overlap successor became authoritative but post-claim startup failed; exiting")
            runner._exit_with_failure = True
            stop = getattr(runner, "stop", None)
            if callable(stop):
                result = stop()
                if inspect.isawaitable(result):
                    await result
            return False
        return True
    if claim == GATEWAY_CLAIM_SUCCESSOR_PENDING:
        return None
    logger.warning(
        "Overlap successor lost the gateway lock/PID claim to another gateway; exiting")
    for adapter in _iter_adapters(runner):
        if getattr(adapter, "supports_overlap_restart", False) is not True:
            continue
        disconnect = getattr(adapter, "disconnect", None)
        if not callable(disconnect):
            continue
        try:
            result = disconnect()
            if inspect.isawaitable(result):
                await result
        except Exception:
            logger.exception("Could not detach losing overlap successor from its hub")
    runner._exit_cleanly = True
    runner._exit_reason = "Overlap successor lost the gateway lock/PID claim; exiting"
    stop = getattr(runner, "stop", None)
    if callable(stop):
        result = stop()
        if inspect.isawaitable(result):
            await result
    return False


def _source_adapter(runner: Any, source: Any) -> Optional[Any]:
    """The intake adapter serving *source*, else None when unresolvable."""
    resolver = getattr(runner, "_intake_adapter_for", None)
    adapter = resolver(source) if callable(resolver) else None
    if adapter is None:
        resolver = getattr(runner, "_adapter_for_source", None)
        adapter = resolver(source) if callable(resolver) else None
    return adapter


def _overlap_adapter(runner: Any, source: Any) -> Optional[Any]:
    adapter = _source_adapter(runner, source)
    return adapter if getattr(adapter, "supports_overlap_restart", False) is True else None


def may_hand_off(runner: Any, source: Any) -> bool:
    """True while another process may still take *source*'s events (either direction of an overlap)."""
    return bool(
        getattr(runner, "_draining", False) or getattr(runner, "_overlap_successor_pending", False)
    ) and _overlap_adapter(runner, source) is not None


def admits_owned_work(runner: Any, source: Any) -> bool:
    adapter = _overlap_adapter(runner, source)
    if adapter is None:
        return False
    predicate = getattr(adapter, "admits_owned_work_while_draining", None)
    if not callable(predicate) or not predicate(source):
        return False
    session_key_for_source = getattr(runner, "_session_key_for_source", None)
    if not callable(session_key_for_source):
        return False
    session_key = session_key_for_source(source)
    return (getattr(runner, "_running_agents", None) or {}).get(session_key) is not None


def admits_local_drain_turn(runner: Any, source: Any) -> bool:
    """True when a drain-window event must run as a normal turn in THIS process.

    Only hub adapters (``supports_overlap_restart``) can hand an event to the
    overlap successor; every other adapter (WhatsApp bridge, webhook,
    api_server, ...) is deferred by the successor until the predecessor exits
    (``defer_primary_adapter`` / ``defer_secondary_adapter``). During the
    restart drain window — admission closed but adapters still connected
    (``_running``, no ``stop()`` task yet) — the draining process is therefore
    the only one that can serve those platforms, and refusing the event loses
    it for as long as the drain lasts. Hub adapters keep the handoff path.
    A source with NO resolvable adapter (restored row, hand-built/internal
    source) keeps the old refusal: nothing proves which transport would serve
    it, and those lanes have their own durable recovery. An external quiesce
    (``_external_drain_active``) and terminal shutdown (``_running`` cleared
    or ``stop()`` already tasked, adapters disconnecting) keep their refusal
    too — only the overlap-drain window opens.
    """
    if not getattr(runner, "_draining", False):
        return False
    if getattr(runner, "_external_drain_active", False):
        return False
    if not getattr(runner, "_running", False):
        return False
    if getattr(runner, "_stop_task", None) is not None or _shutdown_requested(runner):
        return False
    adapter = _source_adapter(runner, source)
    return adapter is not None and getattr(adapter, "supports_overlap_restart", False) is not True


async def handoff_overlap_event(
    runner: Any, event: Any, session_key: str, *,
    target_pid: Optional[int] = None,
    require_successor_ready: bool = False,
) -> bool:
    """Return an unowned event to its shared hub instead of dropping or queueing it.

    Before the successor generation has attached, the hub still accepts the
    handoff: it retains the record with no eligible delivery generation and
    replays it on the successor's attach. The handoff is therefore attempted
    immediately even while ``admits_owned_work_while_draining`` is still False.
    Only a handoff the hub itself refused (a newer delivery won the version
    fence, the hub connection died) is retried, bounded by the
    successor-attach deadline; after that deadline the event may fall through
    to the caller's durable drain queue — the crash-only fallback for a hub
    that will never route it.

    A background result does not need the hub: its row returns to the ledger, and the gateway that
    runs next takes it back (``completion_settlement.return_to_ledger``).

    An accepted handoff leaves the event unfinished here: the receiver owns its
    tick, its recovery record and its Goal Intent. The marks are set after the
    record was serialized and are process-local, so the receiver starts clean.
    """
    from gateway.completion_settlement import return_to_ledger

    adapter = _overlap_adapter(runner, event.source)
    if adapter is None:
        return False
    if (
        require_successor_ready
        and target_pid is None
        and getattr(runner, "_draining", False)
        and getattr(runner, "_restart_task_started", False)
        and not getattr(runner, "_overlap_restart_successor_started", False)
        and not getattr(runner, "_overlap_successor_spawning", False)
    ):
        # Successor-less drain: the hub would exclude this generation and
        # retain the event with no one left to deliver it to. Keep it local.
        return False
    ready = getattr(adapter, "admits_owned_work_while_draining", None)
    handoff = getattr(adapter, "handoff_event", None)
    if not callable(handoff):
        return False
    if target_pid is None and return_to_ledger(event):
        event._gateway_processing_deferred = True
        event._goal_intent_held = None
        return True
    park_deadline: Optional[float] = None
    first_retry_delay = retry_delay = 0.05
    while True:
        if await handoff(event, session_key, target_pid=target_pid) is True:
            event._gateway_processing_deferred = True
            event._goal_intent_held = None
            from gateway.platforms.event import ProcessingOutcome, settle_replay_completion
            settle_replay_completion(event, ProcessingOutcome.SUCCESS)
            return True
        event._gateway_accepted = False
        if not require_successor_ready:
            return False
        if retry_delay == first_retry_delay:
            logger.warning("The hub did not take the event for %s over; retrying until it does", session_key)
        if callable(ready) and ready(event.source):
            # Ready successor: an unbounded retry is correct below.
            park_deadline = None
        else:
            if park_deadline is None:
                park_deadline = time.monotonic() + float(getattr(
                    adapter, "overlap_successor_attach_timeout",
                    DEFAULT_OVERLAP_SUCCESSOR_ATTACH_TIMEOUT_SECONDS,
                ))
            elif time.monotonic() >= park_deadline:
                logger.error(
                    "Hub handoff for %s gave up after the successor-attach "
                    "deadline; leaving the event to the durable drain queue",
                    session_key,
                )
                return False
        # A newer delivery can win the version fence, or the hub connection can
        # fail transiently. Keep the event live and unacknowledged until routing
        # succeeds; falling through would recreate the drain ack/queue bug.
        await asyncio.sleep(retry_delay)
        retry_delay = min(retry_delay * 2, 1.0)


async def handoff_to_overlap_predecessor(
    runner: Any, event: Any, session_key: str,
) -> bool:
    predecessor = _runner_predecessor_pid(runner)
    return predecessor > 0 and await handoff_overlap_event(
        runner, event, session_key, target_pid=predecessor,
    )


_RECONNECT_WAIT_SECONDS = 120.0


def _has_overlap_adapter(runner: Any) -> bool:
    return any(
        getattr(adapter, "supports_overlap_restart", False) is True
        for adapter in _iter_adapters(runner)
    )


_HUB_TRANSPORTS = frozenset({"discord", "matrix", "browser_sidebar"})


def _reconnecting_overlap_adapter(runner: Any) -> bool:
    """True while a hub transport sits in the reconnect queue."""
    for platform in (getattr(runner, "_failed_platforms", None) or {}):
        if str(getattr(platform, "value", platform)).lower() in _HUB_TRANSPORTS:
            return True
    return False


async def _wait_for_reconnecting_overlap_adapters(
    runner: Any, timeout: float = _RECONNECT_WAIT_SECONDS, poll: float = 0.5,
) -> None:
    if _has_overlap_adapter(runner) or not _reconnecting_overlap_adapter(runner):
        return
    logger.info("Overlap restart waiting for hub adapters to reconnect before spawning a successor")
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        await asyncio.sleep(poll)
        if _has_overlap_adapter(runner):
            return
    logger.warning("Hub adapters did not reconnect within %.0fs", timeout)


def _iter_adapters(runner: Any):
    seen = set()
    collections = [getattr(runner, "adapters", {})]
    collections.extend((getattr(runner, "_profile_adapters", {}) or {}).values())
    for collection in collections:
        for adapter in collection.values():
            if id(adapter) not in seen:
                seen.add(id(adapter))
                yield adapter


def can_dispatch_cron(runner: Any) -> bool:
    """Dispatch only from an ordinary running gateway or a hub-verified pending successor."""
    if getattr(runner, "_draining", False) or getattr(runner, "_external_drain_active", False):
        return False
    if not getattr(runner, "_overlap_successor_pending", False):
        return True
    if not getattr(runner, "_launched_as_overlap_successor", False):
        return False
    return any(
        getattr(adapter, "supports_overlap_restart", False) is True
        and getattr(adapter, "_running", False) is True
        for adapter in _iter_adapters(runner)
    )


def _overlap_successor_identity_state(runner: Any, successor_pid: int) -> str:
    """Return live, dead, or unknown without guessing on a missing fingerprint."""
    from gateway.status import _pid_exists, get_process_start_time

    if not _pid_exists(successor_pid):
        return "dead"
    expected_start = getattr(runner, "_overlap_restart_successor_start_time", None)
    current_start = get_process_start_time(successor_pid)
    if current_start is None or expected_start is None:
        return "unknown"
    # A different incarnation at the same PID proves our successor is gone.
    return "live" if current_start == expected_start else "dead"


def handover_systemd_overlap_successor(runner: Any, planned_exit_code: Optional[int]) -> bool:
    """Return whether exit 76 is safe for the original, still-live successor.

    A service-cgroup successor additionally needs a successful MAINPID transfer.
    If notify fails while that successor remains alive, keep the predecessor
    process parked here and retry rather than exiting into either a duplicate
    (75) or an untracked survivor (76). A dead/reused successor permits serial
    supervisor replacement by returning False.
    """
    from gateway.restart import GATEWAY_OVERLAP_RESTART_EXIT_CODE
    from gateway.systemd_notify import handover_main_pid, notify, watchdog_interval_seconds

    if planned_exit_code != GATEWAY_OVERLAP_RESTART_EXIT_CODE:
        return False
    successor_pid = int(getattr(runner, "_overlap_restart_successor_pid", 0))
    managed = getattr(runner, "_overlap_successor_systemd_managed", False) is True
    logged_wait = False
    while True:
        identity = _overlap_successor_identity_state(runner, successor_pid)
        if identity == "dead":
            newer = newest_live_other_pid()
            if newer is not None:
                # Our own successor died but a NEWER generation still lives
                # (a restart was forwarded to it, or it forked the line):
                # serial supervisor replacement would start a duplicate
                # beside it. The unit loses its main pid; no-duplicate wins.
                logger.error(
                    "Overlap successor PID %s is dead but newer generation PID %d "
                    "lives; exiting without supervisor replacement to avoid a duplicate",
                    successor_pid, newer,
                )
                return True
            logger.error(
                "Overlap successor PID %d is dead or its PID was reused; "
                "allowing serial supervisor replacement",
                successor_pid,
            )
            return False
        if identity == "live":
            if not managed:
                return True
            if handover_main_pid(successor_pid):
                # Close the check/notify race: a successor that died during the
                # transfer must not authorize the predecessor's exit 76.
                identity = _overlap_successor_identity_state(runner, successor_pid)
                if identity == "live":
                    return True
                if identity == "dead":
                    return False
            if not logged_wait:
                logger.error(
                    "Could not hand systemd MainPID to live overlap successor PID %d; "
                    "keeping the predecessor parked and retrying without spawning another gateway",
                    successor_pid,
                )
                logged_wait = True
        elif not logged_wait:
            logger.error(
                "Overlap successor PID %d has no verifiable process fingerprint; "
                "keeping the predecessor parked rather than risking a duplicate",
                successor_pid,
            )
            logged_wait = True
        # The shutdown watchdog's hard exit would defeat the no-duplicate
        # recovery if notify stays unavailable. Parking is now intentional.
        watchdog_done = getattr(runner, "_shutdown_watchdog_done", None)
        if watchdog_done is not None:
            watchdog_done.set()
        # This wait holds the event loop, so the watchdog's ping task cannot run while
        # this process is still the unit's main PID (Go twin: PlannedExitPass).
        if watchdog_interval_seconds() is not None:
            notify("WATCHDOG=1")
        time.sleep(0.2)


# Hard-exit actions for the teardown backstops (Go twin: ResolveHardExitAction
# in internal/restartplan). A backstop that fires on a draining predecessor
# must not pick its exit code from its own arm-time default: the supervisor
# reads the code as a unit-level instruction (RestartForceExitStatus=75,
# KillMode=mixed) and kills the whole cgroup — successor included.
HARD_EXIT_REQUESTED = "requested"  # no live successor: the armed code stands
HARD_EXIT_OVERLAP = "overlap"      # verified live successor: exit 76 (handover done/unneeded)
HARD_EXIT_PARK = "park"            # cannot prove either way: do not exit at all


def hard_exit_action(
    successor_identity: str,
    newer_live_generation: bool,
    *,
    systemd_managed: bool = False,
    mainpid_handover_done: bool = False,
) -> str:
    """Map successor evidence to the action a hard-exit backstop must take.

    ``successor_identity`` is the ``_overlap_successor_identity_state`` answer
    ("live"/"dead"/"unknown"/"none"; anything unrecognized is treated as
    unknown). A live successor owns the restart line: exit through the
    overlap code once the MAINPID transfer is done (or was never needed — an
    unmanaged successor), and park while a managed transfer is still failing,
    because both armed codes tell the supervisor it may tear the unit down.
    An unfingerprintable successor is never guessed about: park is the only
    action that cannot kill it or duplicate it. Dead or absent, the registry
    mirror still decides: a NEWER live generation forbids a
    supervisor-restart exit for the same reason a live successor does.
    """
    if successor_identity == "live":
        if not systemd_managed or mainpid_handover_done:
            return HARD_EXIT_OVERLAP
        return HARD_EXIT_PARK
    if successor_identity in ("dead", "none"):
        return HARD_EXIT_OVERLAP if newer_live_generation else HARD_EXIT_REQUESTED
    return HARD_EXIT_PARK  # unknown or unrecognized: never guessed about


def stopping_notify_on_action(action: str) -> bool:
    """May the stop notification be sent for this resolved hard-exit action?

    Only ``requested`` — nothing verifiable carries the restart line —
    permits ``STOPPING=1``. ``overlap`` (a verified successor) and ``park``
    (an unfingerprintable one) both suppress it: sent while this
    predecessor is still MAINPID, the notification deactivates the unit
    under the successor's cgroup and arms TimeoutStopSec against it
    (2026-11-21 incident; Go twin: NotifyStoppingOnAction).
    """
    return action == HARD_EXIT_REQUESTED


def stopping_notify_permitted(runner: Any) -> bool:
    """May THIS draining process still tell systemd it is stopping?

    Read-only twin of ``resolve_hard_exit_action`` (Go twin:
    ResolveRunnerNotifyStopping): the same successor evidence that decides
    a hard exit decides the stop notification, because an armed stop
    notification is the same class of unit-level instruction — sent while
    this predecessor is still MAINPID, ``STOPPING=1`` flipped the incident
    unit to ``deactivating (stop-sigterm)`` with no stop job, and it stayed
    there after the successor took MAINPID (READY=1 is ignored in stop
    states). Unlike the hard-exit resolver this never performs the MAINPID
    transfer: teardown does that at its exit boundary, and the stop head
    only needs to know whether the unit may be told to stop.
    """
    successor_pid = int(getattr(runner, "_overlap_restart_successor_pid", 0) or 0)
    started = getattr(runner, "_overlap_restart_successor_started", False) is True
    if started and successor_pid > 0:
        identity = _overlap_successor_identity_state(runner, successor_pid)
    else:
        identity = "none"
    if identity in ("live", "unknown"):
        # The runner's own successor state is the only evidence here — the
        # mirror cannot turn either into "requested", so do not read it.
        newer = False
    else:
        newer = _newer_live_generation()
    # systemd_managed/mainpid_handover_done defaults are deliberate: they
    # only separate overlap from park, and both stay silent.
    return stopping_notify_on_action(hard_exit_action(identity, newer))


def _newer_live_generation() -> bool:
    """Registry-mirror probe; a failed read adds no evidence either way."""
    try:
        return newest_live_other_pid() is not None
    except Exception:
        logger.debug("Newer-live-generation probe failed during hard-exit planning",
                     exc_info=True)
        return False


def resolve_hard_exit_action(runner: Any) -> str:
    """Resolve the hard-exit action for THIS runner; safe from a watchdog thread.

    Reads only synchronous evidence — /proc identity, the registry mirror,
    systemd notify — never the (possibly wedged) event loop. Performs the
    MAINPID transfer for a managed live successor so the returned overlap
    action is always safe to act on at once; a failing transfer parks, and the
    backstop's re-plan loop retries it. The planned-exit path
    (``handover_systemd_overlap_successor``) makes the same decision at
    teardown time; this is its backstop twin for when teardown never returns.
    """
    successor_pid = int(getattr(runner, "_overlap_restart_successor_pid", 0) or 0)
    started = getattr(runner, "_overlap_restart_successor_started", False) is True
    managed = getattr(runner, "_overlap_successor_systemd_managed", False) is True
    if started and successor_pid > 0:
        identity = _overlap_successor_identity_state(runner, successor_pid)
        if identity == "dead":
            return hard_exit_action("dead", _newer_live_generation())
        handover_done = False
        if identity == "live" and managed:
            from gateway.systemd_notify import handover_main_pid

            if handover_main_pid(successor_pid):
                # Close the check/notify race (as in handover_systemd_overlap_successor):
                # a successor that died during the transfer must not authorize 76.
                identity = _overlap_successor_identity_state(runner, successor_pid)
                handover_done = identity == "live"
        return hard_exit_action(
            identity, False, systemd_managed=managed, mainpid_handover_done=handover_done,
        )
    return hard_exit_action("none", _newer_live_generation())


async def spawn_successor(runner: Any, *, via_service: bool) -> Optional[int]:
    """Start one successor for this gateway process, before its drain wait.

    The successor takes over the platform transports: adapters reconnect on
    it as part of the restart.
    """
    if getattr(runner, "_overlap_restart_successor_started", False):
        return getattr(runner, "_overlap_restart_successor_pid", None)
    # A hub bounce (or any transient hub drop) pulls hub adapters out of
    # runner.adapters until the reconnect watcher brings them back. Spawning
    # in that window used to find no adapter and silently fall back to a
    # successor-less drain, which hands every new event back to a hub with
    # nowhere to deliver it. Wait for the reconnect instead.
    await _wait_for_reconnecting_overlap_adapters(runner)
    for adapter in _iter_adapters(runner):
        if getattr(adapter, "supports_overlap_restart", False) is not True:
            continue
        spawn = getattr(adapter, "spawn_overlap_successor", None)
        if not callable(spawn):
            continue
        readiness_failed = False
        try:
            pid = await spawn(via_service=via_service, predecessor_pid=os.getpid())
        except Exception:
            # Adapters latch immediately after Popen, before registration and
            # readiness waits. Never forget a live child and spawn a second one.
            pid = getattr(adapter, "_last_overlap_successor_pid", None)
            if pid is None:
                raise
            readiness_failed = True
            logger.exception(
                "Overlap successor was spawned but readiness confirmation failed; "
                "retaining the child as the restart successor"
            )
        if pid is None:
            continue
        runner._overlap_restart_successor_started = True
        runner._overlap_restart_successor_pid = int(pid)
        runner._overlap_successor_systemd_managed = (
            getattr(adapter, "_last_overlap_successor_service_managed", False) is True
        )
        successor_start = getattr(adapter, "_last_overlap_successor_start_time", None)
        if successor_start is None:
            from gateway.status import get_process_start_time

            successor_start = get_process_start_time(int(pid))
        runner._overlap_restart_successor_start_time = successor_start
        if not readiness_failed:
            for candidate in _iter_adapters(runner):
                if getattr(candidate, "supports_overlap_restart", False) is not True:
                    continue
                wait_ready = getattr(candidate, "wait_for_overlap_successor", None)
                if callable(wait_ready):
                    await wait_ready()
                mark_ready = getattr(candidate, "mark_overlap_successor_ready", None)
                if callable(mark_ready):
                    mark_ready()
        logger.info("Overlapping gateway successor started as pid %s", pid)
        return int(pid)
    logger.warning(
        "Overlap restart found no connected hub adapter to spawn a successor; "
        "falling back to the legacy drain path"
    )
    return None


def release_authority(runner: Any) -> None:
    """Hand gateway authority to the successor generation at drain START.

    A draining predecessor keeps ONLY the in-flight sessions it already owns:
    the runtime lock, PID file, runtime-status record, control socket and
    every singleton listener (api_server/webhook/whatsapp ports) move to the
    newest generation immediately, so it serves new work on the new code
    while old generations finish theirs. Idempotent.
    """
    from gateway.status import (
        mark_runtime_status_released, owns_gateway_runtime_lock,
        release_gateway_runtime_lock, remove_pid_file,
    )

    if getattr(runner, "_overlap_authority_released", False):
        return
    runner._overlap_authority_released = True
    successor_pid = int(getattr(runner, "_overlap_restart_successor_pid", 0) or 0)
    try:
        mark_runtime_status_released(successor_pid or None)
    except Exception:
        logger.exception("Could not stamp the runtime-status handoff marker")
    if owns_gateway_runtime_lock():
        release_gateway_runtime_lock()
    remove_pid_file()
    _stop_authoritative_control_server(runner)
    _stop_listener_intake(runner)
    logger.warning(
        "Gateway authority released to successor PID %s; this process (PID %d) "
        "drains only its in-flight work",
        successor_pid or "?", os.getpid(),
    )


def _stop_authoritative_control_server(runner: Any) -> None:
    """Close the control socket so the claiming successor can bind it."""
    server = getattr(runner, "_control_server", None)
    cleanup = getattr(server, "cleanup_files", None)
    if callable(cleanup):
        try:
            cleanup()
        except Exception:
            logger.exception("Control-socket cleanup failed during authority release")
    stop = getattr(server, "stop", None)
    if callable(stop):
        try:
            result = stop()
            if inspect.isawaitable(result):
                asyncio.ensure_future(result)
        except Exception:
            logger.exception("Control-socket stop failed during authority release")
    if server is not None:
        runner._control_server = None


def _stop_listener_intake(runner: Any) -> None:
    """Stop singleton listeners (bound ports); outbound delivery continues."""
    for adapter in _iter_adapters(runner):
        stop_intake = getattr(adapter, "stop_intake", None)
        if not callable(stop_intake):
            continue
        try:
            result = stop_intake()
            if inspect.isawaitable(result):
                asyncio.ensure_future(result)
        except Exception:
            logger.exception("Listener intake stop failed during authority release")


def _predecessor_still_draining(runner: Any) -> bool:
    """True while this process is a predecessor whose drain has not reached stop()."""
    return bool(
        getattr(runner, "_draining", False)
        and getattr(runner, "_restart_requested", False)
        and getattr(runner, "_stop_task", None) is None
        and not _shutdown_requested(runner)
    )


def mark_successor_lost(runner: Any) -> None:
    """Forget a dead successor so routing, exit codes and respawn see the truth.

    With the started flag cleared, ``resolve_planned_restart_exit_code`` falls
    back to the ordinary service-restart code, so even if no replacement can be
    started the supervisor revives the gateway instead of trusting a corpse.
    """
    for adapter in _iter_adapters(runner):
        if getattr(adapter, "supports_overlap_restart", False) is not True:
            continue
        lost = getattr(adapter, "mark_overlap_successor_lost", None)
        if callable(lost):
            lost()
    runner._overlap_restart_successor_started = False
    runner._overlap_restart_successor_pid = None


async def watch_successor(
    runner: Any,
    *,
    via_service: bool,
    poll_seconds: float = SUCCESSOR_WATCH_POLL_SECONDS,
    backoff: tuple = SUCCESSOR_RESPAWN_BACKOFF_SECONDS,
) -> None:
    """Keep exactly one live successor for as long as this predecessor drains.

    A successor can die underneath a long drain (hub restart kills its cgroup,
    the tripwire, OOM). Without this, the predecessor keeps answering every new
    message with the queued-for-next-turn notice until its last turn ends.
    """
    from gateway.status import _pid_exists

    attempt = 0
    delay = poll_seconds
    while True:
        # Always yield first: the successor needs a moment to exist, and a
        # respawn that "succeeds" with an instantly dead PID must not spin.
        await asyncio.sleep(delay)
        delay = poll_seconds
        if not _predecessor_still_draining(runner):
            return
        pid = getattr(runner, "_overlap_restart_successor_pid", None)
        if getattr(runner, "_overlap_restart_successor_started", False) and pid and _pid_exists(int(pid)):
            continue
        if pid:
            logger.error(
                "Overlap successor PID %s died while predecessor PID %d is still draining; "
                "starting a replacement successor", pid, os.getpid(),
            )
            mark_successor_lost(runner)
        # Guard EVERY respawn attempt, not just the death announcement:
        # mark_successor_lost clears the latch above, so later cycles reach
        # this point with no pid at all. The restart line may already have
        # advanced past the dead successor (it restarted into its own
        # successor, or a forwarded request reached a newer generation).
        # Respawning then would fork a PARALLEL newest generation — exactly
        # the duplicate the generation array exists to prevent. Keep
        # watching: if every newer generation later dies, the guard reopens
        # and the replacement spawns then.
        if await _newer_generation_continues_line(runner):
            continue
        try:
            # The replacement-spawn window has a successor coming just like
            # the initial pre-attach window: mark it so the hub handoff keeps
            # retaining new events instead of reading a successor-less drain.
            runner._overlap_successor_spawning = True
            try:
                new_pid = await spawn_successor(runner, via_service=via_service)
            finally:
                runner._overlap_successor_spawning = False
        except Exception:
            logger.exception("Replacement overlap successor could not start; retrying")
            new_pid = None
        if new_pid is not None:
            attempt = 0
            continue
        delay = backoff[min(attempt, len(backoff) - 1)]
        attempt += 1


async def _newer_generation_continues_line(runner: Any) -> bool:
    """True when a live generation NEWER than this process already carries the
    restart line (per the hub's successor attestations, or by holding authority).

    Used by ``watch_successor`` to decide whether a dead successor needs a
    replacement: when the line already continues past it, respawning would
    create a second newest generation. An unreachable hub answers False —
    the watcher then keeps its old respawn behavior, and the spawn itself
    needs the hub anyway.
    """
    from gateway.status import get_running_pid

    try:
        array = await generation_array_for_runner(runner)
    except Exception:
        return False
    return array.line_continues(os.getpid(), get_running_pid(cleanup_stale=False) or 0)
