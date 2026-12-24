"""Tracked tasks — the ``track_task`` tool and the background tick loop.


When the user asks to be reminded of something, to keep track of it, or to
be told when it's done, ``track_task`` creates a durable record (per-home
``home_server/tasks.json``) plus one Discord thread per task in the tasks
channel provisioned with the chat module. A gateway background loop —
independent of the cron ticker — posts due reminders straight from the
record (no cron job, no model call), repairs archived or deleted threads,
and flags broken linked cron jobs.

All decisions, message text, and task Discord calls live in the Go module
``internal/hometasks`` (``cmd/hometasks`` stdio bridge, one JSON request on
stdin → one JSON response on stdout — the bot token travels inside the
request, never argv). This module gathers per-profile facts the Go side
cannot own (cron job records, the resolved owner ping) and executes its
verdicts. When no binary can be produced (no Go toolchain, build failure)
the tool reports itself unavailable — a missing reminder is visible to the
user; a wrong one is not.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import subprocess
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from hermes_constants import (
    get_hermes_home,
    reset_hermes_home_override,
    set_hermes_home_override,
)

logger = logging.getLogger(__name__)

_TICK_SECONDS = 60
_BUILD_TIMEOUT_SECONDS = 180
_CALL_TIMEOUT_SECONDS = 120

_binary_lock = threading.Lock()
_binary_cache: Optional[str] = None
_tick_thread: Optional[threading.Thread] = None
_tick_stop = threading.Event()


# ---------------------------------------------------------------------------
# Go bridge
# ---------------------------------------------------------------------------


def _repo_module_dir() -> Optional[Path]:
    """The ``internal/hometasks`` checkout this tree ships, when present."""
    module_dir = Path(__file__).resolve().parents[2] / "internal" / "hometasks"
    if (module_dir / "go.mod").is_file() and (module_dir / "spec.go").is_file():
        return module_dir
    return None


def _source_digest(module_dir: Path) -> str:
    hasher = hashlib.sha256()
    for path in sorted(module_dir.rglob("*.go")):
        hasher.update(str(path.relative_to(module_dir)).encode())
        hasher.update(path.read_bytes())
    return hasher.hexdigest()[:12]


def _cached_binary_path() -> Path:
    module_dir = _repo_module_dir()
    digest = _source_digest(module_dir) if module_dir is not None else "built"
    return get_hermes_home() / "cache" / "hometasks" / f"hometasks-{digest}"


def _go_binary() -> Optional[str]:
    """A usable ``cmd/hometasks`` binary: cached, or built from the checkout.

    Never raises; every failure path returns None (tool unavailable).
    """
    global _binary_cache
    with _binary_lock:
        try:
            cached = Path(_binary_cache) if _binary_cache else None
            if cached and cached.parent == get_hermes_home() / "cache" / "hometasks":
                binary = cached
            else:
                binary = _cached_binary_path()
            if binary.is_file() and os.access(binary, os.X_OK):
                _binary_cache = str(binary)
                return _binary_cache
        except Exception:
            return None
        module_dir = _repo_module_dir()
        if module_dir is None or shutil.which("go") is None:
            logger.warning(
                "track_task unavailable: no hometasks binary and no Go "
                "toolchain to build one (retried on next call)"
            )
            return None
        try:
            binary.parent.mkdir(parents=True, exist_ok=True)
            staging = binary.with_suffix(".tmp")
            build = subprocess.run(
                ["go", "build", "-o", str(staging), "./cmd/hometasks"],
                cwd=module_dir, capture_output=True, text=True,
                timeout=_BUILD_TIMEOUT_SECONDS,
            )
            if build.returncode == 0 and staging.is_file():
                os.replace(staging, binary)  # atomic: concurrent gateways converge
                _binary_cache = str(binary)
                return _binary_cache
            logger.warning(
                "hometasks build failed (go build exit %s): %s",
                build.returncode, (build.stderr or "")[:200],
            )
        except Exception as exc:
            logger.warning("hometasks build failed: %s", exc)
        return None


def _call_bridge(request: Dict[str, Any]) -> Dict[str, Any]:
    """One op through the Go bridge. Raises RuntimeError on unavailability."""
    binary = _go_binary()
    if binary is None:
        raise RuntimeError(
            "the hometasks engine is unavailable (no Go toolchain to build it)"
        )
    run = subprocess.run(
        [binary], input=json.dumps(request),
        capture_output=True, text=True, timeout=_CALL_TIMEOUT_SECONDS,
    )
    if run.returncode != 0 or not run.stdout.strip():
        raise RuntimeError(
            f"hometasks bridge failed (exit {run.returncode}): "
            f"{(run.stderr or '')[:200]}"
        )
    response = json.loads(run.stdout)
    if not isinstance(response, dict):
        raise RuntimeError("hometasks bridge returned a non-object response")
    if not response.get("ok"):
        error = str(response.get("error") or "unknown error")
        if response.get("code") == "corrupt_store":
            raise RuntimeError(
                f"the task store is corrupt and was preserved in place: {error}"
            )
        raise RuntimeError(error)
    return response


# ---------------------------------------------------------------------------
# Per-home environment assembly (the facts Go cannot own)
# ---------------------------------------------------------------------------


def tasks_channel_meta() -> Optional[Dict[str, Any]]:
    """The recorded tasks-channel meta for the currently scoped home."""
    from plugins.home_server.core import load_state

    state = load_state()
    meta = (state.get("channel_meta") or {}).get("tasks")
    if not isinstance(meta, dict) or not meta.get("id"):
        return None
    return meta


def _bridge_env(home: Path) -> Dict[str, Any]:
    """Home/token/guild/channel facts for one bridge request.

    Caller must have bound the home override already.
    """
    from plugins.home_server.core import discord_token, load_state

    meta = tasks_channel_meta()
    if meta is None:
        raise RuntimeError(
            "no tasks channel recorded; run /sethomeserver to provision one"
        )
    state = load_state()
    return {
        "home": str(home),
        "token": discord_token(),
        "guild_id": str(state.get("guild_id") or ""),
        "channel": {
            "id": str(meta.get("id")),
            "kind": int(meta.get("kind") or 0),
            "tags": dict(meta.get("tags") or {}),
        },
    }


def _gather_job_facts(job_ids: List[str]) -> Dict[str, Any]:
    """Health facts for linked cron jobs, from the currently scoped store."""
    from cron.constants import FIRE_CLAIM_TTL_SECONDS
    from cron.executions import list_executions
    from cron.quota_hold import hold_active
    from cron.unreachable_retry import STATE_KEY
    from cron.jobs import (
        _claim_is_live,
        _oneshot_run_claim_ttl_seconds,
        effective_job_state,
        get_job,
    )

    now = datetime.now(timezone.utc)
    facts: Dict[str, Any] = {}
    for job_id in job_ids:
        job = get_job(job_id)
        runs = list_executions(job_id=job_id)  # newest first
        latest = runs[0] if runs else {}
        status = str(latest.get("status") or "")
        execution = {
            "latest_execution_status": status,
            "latest_execution_error": str(latest.get("error") or ""),
        }
        if job is None:
            facts[job_id] = {"exists": False, **execution}
            continue
        run_claim = job.get("run_claim")
        fire_claim = job.get("fire_claim")
        run_live = _claim_is_live(run_claim, now, _oneshot_run_claim_ttl_seconds())
        fire_live = _claim_is_live(fire_claim, now, FIRE_CLAIM_TTL_SECONDS)
        raw_schedule = job.get("schedule")
        schedule: Dict[str, Any] = raw_schedule if isinstance(raw_schedule, dict) else {}
        facts[job_id] = {
            "exists": True,
            "checked_at": now.isoformat(),
            # A quiet run delivers nothing, so look past it to the last delivery.
            "delivered_at": None if latest.get("delivery_outcome") is None else next(
                (run["finished_at"] for run in runs if run["delivery_outcome"] == "delivered"), ""),
            "enabled": bool(job.get("enabled", True)),
            "paused": effective_job_state(job) == "paused",
            "state": effective_job_state(job),
            "kind": str(schedule.get("kind") or ""),
            "last_status": str(job.get("last_status") or ""),
            "last_error": str(job.get("last_error") or ""),
            "last_delivery_error": str(job.get("last_delivery_error") or ""),
            "delivery": str(job.get("deliver") or ""),
            "failure_streak": int(job.get("failure_streak") or 0),
            "next_run_at": str(job.get("next_run_at") or ""),
            "last_run_at": str(job.get("last_run_at") or ""),
            "run_claim_live": run_live,
            "fire_claim_live": fire_live,
            **execution,
            "scheduler_retry": bool((job.get(STATE_KEY) or {}).get("attempt"))
            or hold_active(job, now),
            "interrupted": bool((run_claim or fire_claim) and not (run_live or fire_live)
                                and status not in ("completed", "failed")),
        }
    return facts


# ---------------------------------------------------------------------------
# Tool availability + handler
# ---------------------------------------------------------------------------


def tool_available() -> bool:
    """check_fn for the registry: a recorded tasks channel + a bridge binary."""
    try:
        if tasks_channel_meta() is None:
            return False
        return _go_binary() is not None
    except Exception:
        return False


def _relative_to_rfc3339(value: str) -> str:
    """Use the same duration bounds and timestamp grammar as task edits."""
    return _call_bridge({"op": "parse_time", "at": value.strip()})["at"]


def _require(args: Dict[str, Any], *names: str) -> None:
    for name in names:
        if not str(args.get(name) or "").strip():
            raise RuntimeError(f"track_task: {name} is required")


def _build_wake(args: Dict[str, Any]) -> Dict[str, Any]:
    wake = args.get("wake")
    if not isinstance(wake, dict):
        raise RuntimeError(
            "track_task: wake is required — give a due time, a new cron job, "
            "an existing cron job id, or a check-by time"
        )
    kind = str(wake.get("kind") or "")
    if kind == "due":
        _require(wake, "at")
        out: Dict[str, Any] = {"kind": "due", "due_at": _relative_to_rfc3339(str(wake["at"]))}
        repeat = wake.get("repeat_seconds", 0)
        if type(repeat) is not int or repeat < 0:
            raise ValueError("repeat_seconds must be a non-negative integer")
        if repeat > 0:
            out["repeat_every_seconds"] = repeat
        return out
    if kind == "job":
        _require(wake, "prompt", "schedule")
        return {"kind": "job", "prompt": str(wake["prompt"]), "schedule": str(wake["schedule"])}
    if kind == "existing_job":
        _require(wake, "job_id")
        return {"kind": "existing_job", "job_id": str(wake["job_id"])}
    if kind == "check_by":
        _require(wake, "at")
        return {"kind": "check_by", "check_by": _relative_to_rfc3339(str(wake["at"]))}
    raise RuntimeError(f"track_task: unknown wake kind {kind!r}")


def _seed_thread(thread_id: str, thread_name: str, opening_text: str) -> None:
    """Mark participation + seed the thread session (shared hermes_starts code)."""
    if not thread_id:
        return
    try:
        from plugins.hermes_starts import (
            _mark_participated_thread,
            _seed_thread_session,
        )

        _mark_participated_thread(thread_id)
        if _seed_thread_session(thread_id, thread_name, opening_text) is None:
            logger.warning("task thread %s session seed did not land", thread_id)
    except Exception:
        logger.warning("task thread %s seeding failed", thread_id, exc_info=True)


def _with_owner(env: Dict[str, Any]) -> Dict[str, Any]:
    try:
        from plugins.hermes_starts import _resolve_ping_targets

        decision = _resolve_ping_targets(env["token"])
        if decision.get("ok") and decision.get("owner"):
            return dict(env, owner_id=str(decision["owner"]))
    except Exception:
        logger.warning("Task owner resolution failed; will retry", exc_info=True)
    return env


def _setup_watchers(home: Path, env: Dict[str, Any], task_id: str = "") -> List[str]:
    from cron.jobs import _jobs_lock, use_cron_store

    failures = []
    with use_cron_store(home), _jobs_lock():
        plan = _call_bridge(dict(env, op="watchers", task_id=task_id))
        for item in plan.get("work") or []:
            try:
                _setup_watcher(env, item)
            except Exception as exc:
                if task_id:
                    raise  # synchronous create compensates and returns the error
                failures.append((item["task_id"], str(exc)))

    # A failed notification must not block another watcher or hold cron's lock.
    errors = []
    for failed_id, reason in failures:
        try:
            _call_bridge(dict(env, op="watcher_error", task_id=failed_id, reason=reason))
        except Exception as exc:
            errors.append(f"Task {failed_id}: {reason}; could not report: {exc}")
    return errors


def _setup_watcher(env: Dict[str, Any], item: Dict[str, Any]) -> None:
    from cron.jobs import create_job, get_job, load_jobs, resume_job

    reason = item["pause_reason"]
    if item["job_id"]:
        job = get_job(item["job_id"])
        if not job:
            raise RuntimeError("linked watcher disappeared during setup")
    else:
        job = next((j for j in load_jobs() if j.get("paused_reason") == reason), None)
        if not job:
            job = create_job(prompt=item["prompt"], schedule=item["schedule"],
                             deliver=item["delivery"], name=f"task-{item['task_id']}",
                             paused=True, paused_reason=reason)
        _call_bridge(dict(env, op="link_job", task_id=item["task_id"], link_job_id=job["id"]))
    if job.get("paused_reason") == reason and not resume_job(job["id"]):
        raise RuntimeError("could not activate linked watcher")
    _call_bridge(dict(env, op="activated", task_id=item["task_id"], link_job_id=job["id"]))


def _validate_watcher(home: Path, wake: Dict[str, Any]) -> None:
    if wake["kind"] not in ("existing_job", "job"):
        return
    from cron.jobs import _next_run_or_reject_past_oneshot, get_job, parse_schedule, use_cron_store
    from cron.lifecycle_guard import check_gateway_lifecycle

    with use_cron_store(home):
        if wake["kind"] == "existing_job":
            if get_job(wake["job_id"]) is None:
                raise RuntimeError(f"track_task: no cron job {wake['job_id']!r} to attach")
            return
        check_gateway_lifecycle(wake["prompt"], None)
        schedule = wake["schedule"]
        try:
            parsed = parse_schedule(schedule)
            if parsed.get("minutes") == 0:
                raise ValueError("interval must be positive")
            if not _next_run_or_reject_past_oneshot(parsed, "task watcher", schedule, ""):
                raise ValueError("no next run")
        except (ValueError, OverflowError) as exc:
            raise ValueError(f"Invalid watcher schedule: {exc}") from exc


def _create(args: Dict[str, Any], home: Path, env: Dict[str, Any]) -> Dict[str, Any]:
    _require(args, "title", "what", "hear_back", "stop_condition")
    wake = _build_wake(args)
    _validate_watcher(home, wake)
    task_id = _call_bridge({"op": "next_id"})["id"]
    create_req = dict(_with_owner(env))
    create_req["op"] = "create"
    create_req["create"] = {
        "id": task_id,
        "title": str(args["title"]).strip(),
        "type": str(args.get("task_type") or "reminder"),
        "what": str(args["what"]).strip(),
        "hear_back": str(args["hear_back"]).strip(),
        "stop_condition": str(args["stop_condition"]).strip(),
        "source_link": str(args.get("source_link") or ""),
        "wake": wake,
    }
    try:
        result = _call_bridge(create_req)
    except Exception as exc:
        # The subprocess can die after saving but before returning the ID.
        records = _call_bridge(dict(env, op="list", include_closed=True))
        saved = next((t for t in records.get("tasks") or [] if t["id"] == task_id), None)
        if not saved:
            raise
        result = {"task": saved, "pending": str(exc)}
    task = result.get("task") or {}
    thread_id = str(task.get("thread_id") or "")

    if result.get("pending"):
        return {"ok": True, "task_id": task_id, "state": task.get("state"),
                "note": f"Task saved, thread confirmation pending. Do not recreate. {result['pending']}"}

    if wake["kind"] == "job":
        try:
            _setup_watchers(home, env, task_id)
        except Exception as exc:
            _compensate_drop(env, task.get("id"), f"cron job creation failed: {exc}")
            raise

    task["thread_name"] = str(result.get("thread_url") or "").rsplit("/", 1)[-1]
    _seed_thread(thread_id, str(args["title"]).strip(), str(result.get("opening_text") or ""))
    return {
        "ok": True,
        "task_id": task.get("id"),
        "state": task.get("state"),
        "thread_id": thread_id,
        "thread_url": result.get("thread_url"),
        "note": "Task created. Reply to the user with the thread link.",
    }


def _compensate_drop(env: Dict[str, Any], task_id: Any, reason: str) -> None:
    try:
        _call_bridge(dict(env, op="drop", ref=str(task_id or ""), reason=reason))
        _remove_watchers(Path(env["home"]), str(task_id))
    except Exception:
        logger.warning("compensation pending for task %s", task_id, exc_info=True)
        raise RuntimeError(f"Task {task_id} saved; cleanup pending. Check before retrying.")


def _remove_watchers(home: Path, task_id: str = "") -> None:
    from cron.jobs import _jobs_lock, get_job, load_jobs, remove_job, use_cron_store

    request = {"op": "removals", "home": str(home), "task_id": task_id}
    if not _call_bridge(request).get("pending"):
        return
    with use_cron_store(home), _jobs_lock():
        # Re-read after locking: another process may already have acknowledged it.
        for item in _call_bridge(request).get("pending") or []:
            job_id = item["job_id"]
            if not job_id:
                job_id = next((j["id"] for j in load_jobs()
                               if j.get("paused_reason") == item["pause_reason"]), "")
            # remove_job also resolves names. Never pass it a vanished ID.
            if job_id and get_job(job_id) is not None:
                if not remove_job(job_id) or get_job(job_id) is not None:
                    raise RuntimeError(f"Watcher cleanup pending for task {item['task_id']}")
            _call_bridge({"op": "removed", "home": str(home), "removal": item})


def _finish_or_drop(args: Dict[str, Any], home: Path, env: Dict[str, Any], op: str) -> Dict[str, Any]:
    ref = str(args.get("task_id") or args.get("thread_id") or "")
    if not ref:
        raise RuntimeError("track_task: task_id or thread_id is required")
    text_key = "result" if op == "finish" else "reason"
    _require(args, text_key)
    if op == "finish":
        env = _with_owner(env)
    response = _call_bridge(
        dict(env, op=op, ref=ref, **{text_key: str(args[text_key])})
    )
    # The bridge only flags feature-created jobs; a pre-existing linked job
    # is never touched.
    remove_job_id = str(response.get("remove_job_id") or "")
    if remove_job_id or response["task"]["wake"].get("setup_key"):
        try:
            _remove_watchers(home, response["task"]["id"])
        except Exception as exc:
            raise RuntimeError(f"Task {response['task']['id']} closed; watcher cleanup pending: {exc}") from exc
    return {
        "ok": True,
        "task_id": (response.get("task") or {}).get("id"),
        "state": (response.get("task") or {}).get("state"),
        "already_done": bool(response.get("already_done")),
        "thread_url": response.get("thread_url"),
        "removed_job_id": remove_job_id or None,
    }


def handle_track_task(args: Dict[str, Any], **_kwargs: Any) -> str:
    """Registry handler for the track_task tool. Returns a JSON string."""
    home = get_hermes_home()
    try:
        action = str(args.get("action") or "")
        env = _bridge_env(home)
        if action == "create":
            result = _create(args, home, env)
        elif action == "list":
            response = _call_bridge(
                dict(env, op="list", include_closed=bool(args.get("include_closed")))
            )
            result = {"ok": True, "tasks": response.get("tasks") or []}
        elif action == "update":
            updates = args.get("updates")
            if not isinstance(updates, dict) or not updates:
                raise RuntimeError("track_task: updates object is required")
            ref = str(args.get("task_id") or args.get("thread_id") or "")
            if not ref:
                raise RuntimeError("track_task: task_id or thread_id is required")
            if updates.get("needs_you"):
                env = _with_owner(env)
            response = _call_bridge(dict(env, op="update", ref=ref, update=updates))
            result = {"ok": True, "task": response.get("task")}
        elif action in ("finish", "drop"):
            result = _finish_or_drop(args, home, env, action)
        else:
            raise RuntimeError(
                f"track_task: unknown action {action!r} "
                "(create, list, update, finish, drop)"
            )
    except Exception as exc:
        return json.dumps({"ok": False, "error": str(exc)})
    return json.dumps(result)


# ---------------------------------------------------------------------------
# Startup provisioning (Behaviour B) — create ONLY the tasks channel for a
# home provisioned before the tasks channel existed.
# ---------------------------------------------------------------------------


def ensure_tasks_channel_at_startup(home: Path) -> bool:
    """Provision just the tasks channel for an already-provisioned home.

    Gates, in order: guild configured, a state file exists (the first
    provision is always an explicit /sethomeserver), the chat module is
    enabled, and no tasks channel meta is recorded. The meta's presence is
    the gate: a user-deleted tasks channel is never recreated here.
    """
    from plugins.home_server.core import state_path

    token = set_hermes_home_override(str(home))
    try:
        return state_path().is_file() and _provision_tasks_channel(home)
    finally:
        reset_hermes_home_override(token)


def _provision_tasks_channel(home: Path) -> bool:
    from plugins.home_server.core import (
        CHANNEL_TYPE_FORUM,
        CHANNEL_TYPE_TEXT,
        TASKS_FORUM_TAGS,
        HomeServerError,
        discord_client,
        state_lock,
        load_home_server_config,
        load_state,
        save_state,
    )

    with state_lock():
        config = load_home_server_config()
        if not config["guild_id"] or not config["modules"].get("chat"):
            return False
        state = load_state()
        if not state:
            return False
        meta = state.setdefault("channel_meta", {})
        if meta.get("tasks"):
            return False
        category_id = str((state.get("categories") or {}).get("chat") or "")
        guild_id = str(state.get("guild_id") or "")
        if not category_id or guild_id != config["guild_id"]:
            return False
        client = discord_client()
        # A create may have landed before a lost response or state save.
        existing = next((c for c in client.list_guild_channels(guild_id)
                         if c.get("name") == "tasks" and str(c.get("parent_id")) == category_id
                         and c.get("type") in (CHANNEL_TYPE_FORUM, CHANNEL_TYPE_TEXT)), None)
        if existing:
            created, kind = existing, existing["type"]
        else:
            try:
                kind = CHANNEL_TYPE_FORUM
                created = client.create_channel(
                    guild_id, name="tasks", kind=kind, parent_id=category_id,
                    available_tags=TASKS_FORUM_TAGS,
                )
            except HomeServerError as exc:
                if exc.status != 400:
                    raise
                kind = CHANNEL_TYPE_TEXT
                created = client.create_channel(
                    guild_id, name="tasks", kind=kind, parent_id=category_id,
                )
        tags = (
            client.ensure_forum_tags(str(created["id"]), TASKS_FORUM_TAGS)
            if kind == CHANNEL_TYPE_FORUM
            else {}
        )
        channel_id = str(created["id"])
        meta["tasks"] = {"id": channel_id, "kind": kind, "tags": tags}
        # Record in the channels map too so the next reconcile's stored-id
        # match finds it instead of creating a second one.
        chat_channels = state.setdefault("channels", {}).setdefault("chat", {})
        chat_channels["tasks"] = channel_id
        save_state(state)
        logger.info("Provisioned tasks channel %s in %s", channel_id, home)
        return True


# ---------------------------------------------------------------------------
# Tick loop
# ---------------------------------------------------------------------------


def _task_homes() -> List[Path]:
    """Homes to tick: the launch home, plus every served profile under
    ``gateway.multiplex_profiles`` (mirrors the sparks seeder)."""
    try:
        from hermes_cli.profiles import profiles_to_serve

        gateway_cfg: Dict[str, Any] = {}
        try:
            from hermes_cli.config import load_config_readonly

            gateway_cfg = (load_config_readonly() or {}).get("gateway") or {}
        except Exception:
            pass
        launch = get_hermes_home()
        if not gateway_cfg.get("multiplex_profiles"):
            return [launch]
        homes = [home for _name, home in profiles_to_serve(
            multiplex=True,
            profile_allowlist=gateway_cfg.get("multiplex_profile_allowlist"),
        )]
        resolved = {home.resolve() for home in homes}
        if launch.resolve() not in resolved:
            homes.append(launch)
        return homes
    except Exception:
        logger.warning("hometasks profile enumeration failed", exc_info=True)
        return [get_hermes_home()]


def _task_incident(problem: str) -> None:
    """Do not write incident state into a potentially corrupt task store."""
    from plugins.home_server import core

    if not problem and not core.load_state().get("task_incident"):
        return
    with core.state_lock():
        state = core.load_state()
        if state.get("task_incident", "") == problem:
            return
        if problem:
            routes = state.get("channels") or {}
            targets = ((routes.get("notifications") or {}).get("other"),
                       (routes.get("chat") or {}).get("inbox"))
            for target in filter(None, targets):
                try:
                    core.discord_client().post_embed(str(target), {
                        "title": "Tracked tasks need attention", "description": problem,
                    })
                    break
                except core.HomeServerError as exc:
                    logger.warning("Task notice failed: %s", exc)
            else:
                logger.warning("No usable channel for task notice: %s", problem)
                return  # retry rather than acknowledge a failed notification
            state["task_incident"] = problem
        else:
            state.pop("task_incident", None)
        core.save_state(state)


def _retarget_watcher(target: Dict[str, str]) -> None:
    from cron.jobs import get_job, update_job

    job = get_job(target["job_id"])
    if not job or job.get("deliver") != target["previous"]:
        return  # removed or already changed since the tick's snapshot
    # Update only the generated link at the end, never watcher instructions.
    prefix, separator, tail = job["prompt"].rpartition("- The task's Discord thread is ")
    updates = {"deliver": target["delivery"]}
    if separator and tail.startswith("https://discord.com/channels/"):
        updates["prompt"] = prefix + separator + target["url"] + tail[len(tail.split()[0]):]
    update_job(job["id"], updates)


def _tick_home(home: Path) -> None:
    """One tick for one home: gather cron facts, run the Go tick, seed any
    threads the tick (re)created."""
    if not (home / "home_server" / "tasks.json").is_file():
        return
    token = set_hermes_home_override(str(home))
    try:
        listed = _call_bridge({"home": str(home), "op": "list"})
        cleanup_problem = ""
        try:
            _remove_watchers(home)
        except Exception as exc:
            logger.warning("Watcher cleanup pending: %s", exc)
            cleanup_problem = "Task watcher cleanup pending. Check the cron store and permissions."
        if not listed.get("tasks"):
            _task_incident(cleanup_problem)
            return
        env = _bridge_env(home)
        if any(not task.get("owner_id") for task in listed["tasks"]):
            env = _with_owner(env)
        job_ids = [
            str((task.get("wake") or {}).get("job_id"))
            for task in listed.get("tasks") or []
            if (task.get("wake") or {}).get("kind") in ("job", "existing_job")
            and (task.get("wake") or {}).get("job_id")
        ]
        facts: Dict[str, Any] = {}
        if job_ids:
            from cron.jobs import use_cron_store

            with use_cron_store(home):
                for job_id in set(job_ids):
                    try:
                        facts.update(_gather_job_facts([job_id]))
                    except Exception as exc:
                        logger.warning("Cannot check cron job %s: %s", job_id, exc)
                        facts[job_id] = {"unavailable": True}
        result = _call_bridge(dict(env, op="tick", jobs=facts))
        for new_thread in result.get("new_threads") or []:
            _seed_thread(
                str(new_thread.get("thread_id") or ""),
                str(new_thread.get("thread_name") or ""),
                str(new_thread.get("opening_text") or ""),
            )
        if any((task.get("wake") or {}).get("setup_key") for task in listed["tasks"]):
            errors = _setup_watchers(home, env)
            if errors:
                result["errors"] = (result.get("errors") or []) + errors
        if result.get("retarget"):
            from cron.jobs import use_cron_store

            with use_cron_store(home):
                for target in result["retarget"]:
                    _retarget_watcher(target)
        for error in result.get("errors") or []:
            logger.warning("hometasks tick: %s", error)
        problem = "Some task updates failed. Check Discord permissions and run /sethomeserver."
        _task_incident(problem if result.get("errors") else cleanup_problem)
    except Exception as exc:
        logger.warning("Task processing failed for %s: %s", home, exc)
        if "store is corrupt" in str(exc):
            _task_incident("Task tracking is paused. The corrupt home_server/tasks.json was "
                           "preserved. Repair it or restore it from backup.")
        else:
            _task_incident("Task tracking is interrupted. Check the tasks channel and bot "
                           "permissions, then run /sethomeserver. Reminders may be late.")
    finally:
        reset_hermes_home_override(token)


def _tick_loop() -> None:
    # First pass immediately (startup provisioning + catch-up after
    # downtime), then once a minute.
    attempts: Dict[Path, int] = {}
    while not _tick_stop.is_set():
        for home in _task_homes():
            if attempts.get(home, 0) < 3:
                try:
                    ensure_tasks_channel_at_startup(home)
                    attempts[home] = 3
                except Exception as exc:
                    terminal = getattr(exc, "status", None) in (401, 403)
                    attempts[home] = 3 if terminal else attempts.get(home, 0) + 1
                    logger.warning("Tasks channel provisioning failed for %s: %s", home, exc)
            try:
                _tick_home(home)
            except Exception:
                logger.warning("hometasks tick failed for %s", home, exc_info=True)
        _tick_stop.wait(_TICK_SECONDS)


def start_tick_loop() -> None:
    """Spawn the daemon tick thread once per process (gateway start hook)."""
    global _tick_thread
    with _binary_lock:
        if _tick_thread is not None and _tick_thread.is_alive():
            return
        _tick_stop.clear()
        _tick_thread = threading.Thread(
            target=_tick_loop, daemon=True, name="home-server-tasks-tick"
        )
        _tick_thread.start()


# ---------------------------------------------------------------------------
# Plugin registration
# ---------------------------------------------------------------------------

_TASKS_PROMPT = """## Tracked tasks

When the user asks you to remind them of something, keep track of it, or tell them when it's done, use the `track_task` tool — never answer with a bare verbal promise or a cron job alone. `track_task` creates a durable task with its own thread in the home server's tasks channel; a background loop posts due reminders, watches any linked cron job, and repairs the thread if it is archived or deleted. When you create a task, link its thread in your reply. Recurring digests and reports still belong in cron, not `track_task`. Do not import past to-dos or assemble a backlog unless the user asks.

If a task needs input, call `track_task` with action="update", task_id and updates={"needs_you": "your specific question"}. This pings the owner once in the thread without stopping the wake. Reuse the same wording for the same need. When answered, clear it with updates={"needs_you": ""}."""

_TOOL_SCHEMA = {
    "name": "track_task",
    "description": (
        "Track something the user asked to be reminded about, kept an eye on, "
        "or told about when done. Creates a durable task with its own Discord "
        "thread; a background loop posts reminders and watches linked cron jobs."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["create", "list", "update", "finish", "drop"],
                "description": "create a task, list tasks, edit a task, finish with a result, or drop quietly",
            },
            "title": {"type": "string", "description": "short task title (create)"},
            "task_type": {
                "type": "string",
                "enum": ["reminder", "waiting"],
                "description": "reminder = you owe the user a ping; waiting = waiting on someone/something (create)",
            },
            "what": {"type": "string", "description": "what is being tracked (create)"},
            "hear_back": {"type": "string", "description": "when the user will hear back (create)"},
            "stop_condition": {"type": "string", "description": "when tracking ends (create)"},
            "source_link": {"type": "string", "description": "optional link back to the source (create)"},
            "wake": {
                "type": "object",
                "description": "what wakes this task — required on create",
                "properties": {
                    "kind": {
                        "type": "string",
                        "enum": ["due", "job", "existing_job", "check_by"],
                        "description": "due = remind at a time; job = new cron job watches; existing_job = watch a job the user already has; check_by = needs the user after a deadline",
                    },
                    "at": {"type": "string", "description": "RFC3339 timestamp or duration like 30m/2h/1d (due, check_by)"},
                    "repeat_seconds": {"type": "integer", "description": "repeat interval in seconds (due, optional)"},
                    "prompt": {"type": "string", "description": "what the new cron job checks (job)"},
                    "schedule": {"type": "string", "description": "cron schedule: 30m, every 2h, 0 9 * * *, ... (job)"},
                    "job_id": {"type": "string", "description": "id of the user's existing cron job (existing_job)"},
                },
                "required": ["kind"],
            },
            "task_id": {"type": "string", "description": "task id (update, finish, drop)"},
            "thread_id": {"type": "string", "description": "thread id also identifies the task (update, finish, drop)"},
            "updates": {
                "type": "object",
                "description": "fields to change (update)",
                "properties": {
                    "title": {"type": "string"},
                    "what": {"type": "string"},
                    "hear_back": {"type": "string"},
                    "stop_condition": {"type": "string"},
                    "source_link": {"type": "string"},
                    "due_at": {"type": "string"},
                    "repeat_every_seconds": {"type": "integer"},
                    "check_by": {"type": "string"},
                    "needs_you": {
                        "type": "string",
                        "description": "Question to ping the owner once in the task thread. Reuse wording until the need changes; empty string clears it after an answer. Omit to leave unchanged.",
                    },
                },
            },
            "result": {"type": "string", "description": "the outcome to post (finish)"},
            "reason": {"type": "string", "description": "why the task is dropped (drop)"},
            "include_closed": {"type": "boolean", "description": "include done/dropped tasks (list)"},
        },
        "required": ["action"],
    },
}


def _tasks_prompt_section(session_info: Any) -> str:
    """Static section, present exactly when the session was given ``track_task``: naming an
    absent tool invites hallucinated calls. A session's tools are resolved before its prompt,
    so reading them never starts a bridge build here. Callers without a session share the
    tool's own check. Empty string = section skipped.
    """
    names = session_info.get("tool_names")
    offered = tool_available() if names is None else "track_task" in names
    return _TASKS_PROMPT if offered else ""


def register(ctx: Any) -> None:
    """Plugin entry point: the tool, the tick hook, the prompt section."""
    ctx.register_tool(
        "track_task",
        toolset="home_server",
        schema=_TOOL_SCHEMA,
        handler=handle_track_task,
        check_fn=tool_available,
        description="Tracked tasks with Discord threads",
        emoji="🧵",
    )
    ctx.register_hook("on_gateway_start", lambda **_kw: start_tick_loop())
    ctx.register_system_prompt_section("home_server_tasks", _tasks_prompt_section)
