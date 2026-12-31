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
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from hermes_constants import (
    get_hermes_home,
    reset_hermes_home_override,
    set_hermes_home_override,
)

logger = logging.getLogger(__name__)


def _redact(text: Any) -> str:
    """Cron or exception text without its credentials. It ends up in the task
    file, in Discord and in the model's context."""
    from cron.scheduler_delivery import _redact_cron_payload

    return _redact_cron_payload(str(text or ""), "task text", redact_url_credentials=True)


class _RedactedLog(logging.Filter):
    """Most of what this module logs is exception text, tracebacks included."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.exc_info:
            record.exc_text = _redact(logging.Formatter().formatException(record.exc_info))
            record.exc_info = None
        record.msg, record.args = _redact(record.getMessage()), ()
        return True


logger.addFilter(_RedactedLog())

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
            # Another process may build the same binary, so never share a path.
            with tempfile.TemporaryDirectory(dir=binary.parent) as staging_dir:
                staging = Path(staging_dir) / binary.name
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
                build.returncode, build.stderr,  # whole: the log filter does not recognise a cut credential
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
            f"{_redact(run.stderr)[:200]}"  # a cut credential is not recognised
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
    """Health facts for linked cron jobs, each with the time it was read."""
    from cron.jobs import _jobs_lock

    facts: Dict[str, Any] = {}
    for job_id in job_ids:
        # One reader at a time, so a later time always means later facts.
        with _jobs_lock():
            now = datetime.now(timezone.utc)
            try:
                facts[job_id] = _job_facts(job_id, now)
            except Exception as exc:
                logger.warning("Cannot check cron job %s: %s", job_id, exc)
                facts[job_id] = {"unavailable": True}
        facts[job_id]["checked_at"] = now.isoformat()
    return facts


def _job_facts(job_id: str, now: datetime) -> Dict[str, Any]:
    from cron.constants import FIRE_CLAIM_TTL_SECONDS
    from cron.executions import latest_execution, list_executions
    from cron.quota_hold import hold_active
    from cron.unreachable_retry import STATE_KEY
    from cron.jobs import (
        _claim_is_live,
        _oneshot_run_claim_ttl_seconds,
        effective_job_state,
        get_job,
        get_ticker_success_age,
    )

    # Read before the job: a pass that ended by then and left the job late really
    # passed it over.
    idle = get_ticker_success_age()
    ran = "" if idle is None else (datetime.now(timezone.utc) - timedelta(seconds=idle)).isoformat()
    job = get_job(job_id)
    # Newest first. An attempt that never started says nothing about the job.
    runs = list_executions(job_id=job_id, include_unstarted=False)
    latest = runs[0] if runs else {}
    status = str(latest.get("status") or "")
    execution = {
        "latest_execution_status": status,
        "latest_execution_error": _redact(latest.get("error")),
    }
    if job is None:
        return {"exists": False, **execution}
    run_claim = job.get("run_claim")
    fire_claim = job.get("fire_claim")
    run_live = _claim_is_live(run_claim, now, _oneshot_run_claim_ttl_seconds())
    fire_live = _claim_is_live(fire_claim, now, FIRE_CLAIM_TTL_SECONDS)
    # A claim nobody holds any more is a run cut short, unless the attempt behind
    # it never started. Claims made outside the ledger leave no attempt at all.
    abandoned = bool((run_claim or fire_claim) and not (run_live or fire_live))
    delivered = list_executions(job_id=job_id, limit=1, delivery_outcome="delivered")
    raw_schedule = job.get("schedule")
    schedule: Dict[str, Any] = raw_schedule if isinstance(raw_schedule, dict) else {}
    return {
        "exists": True,
        # A quiet run delivers nothing, so this is the last delivery, not the last
        # run. An older ledger does not say what became of a run's output, and one
        # that dropped every run of this job says nothing about it.
        "delivered_at": None if status in ("", "completed") and latest.get("delivery_outcome") is None
        else (delivered[0]["finished_at"] if delivered else ""),
        "enabled": bool(job.get("enabled", True)),
        "paused": effective_job_state(job) == "paused",
        "state": effective_job_state(job),
        "kind": str(schedule.get("kind") or ""),
        "last_status": str(job.get("last_status") or ""),
        "last_error": _redact(job.get("last_error")),
        "last_delivery_error": _redact(job.get("last_delivery_error")),
        "delivery": str(job.get("deliver") or ""),
        "failure_streak": int(job.get("failure_streak") or 0),
        "next_run_at": str(job.get("next_run_at") or ""),
        "last_run_at": str(job.get("last_run_at") or ""),
        "run_claim_live": run_live,
        "fire_claim_live": fire_live,
        **execution,
        "scheduler_ran_at": ran,
        "scheduler_retry": bool((job.get(STATE_KEY) or {}).get("attempt"))
        or hold_active(job, now),
        "interrupted": abandoned and (status in ("running", "unknown") or latest_execution(job_id) is None),
    }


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


def _seed_thread(thread_id: str, thread_name: str, opening_text: str, marker: str) -> bool:
    """Mark participation + seed the thread session (shared hermes_starts code).
    True only once both are known to have landed."""
    try:
        import plugins.hermes_starts as starts

        starts._mark_participated_thread(thread_id)
        if _session_mentions(thread_id, marker) or starts._seed_thread_session(thread_id, thread_name, opening_text):
            return True
        logger.warning("task thread %s session seed did not land", thread_id)
    except Exception:
        logger.warning("task thread %s seeding failed", thread_id, exc_info=True)
    return False


def _session_mentions(thread_id: str, marker: str) -> bool:
    """Whether the thread's conversation has already been opened with this task.
    The opening's text follows the task, so compare the marker, and look past
    compaction, which moves the opening out of the live transcript."""
    from hermes_state_registry import acquire, release_or_close

    db = acquire()
    try:
        session_id = db.find_session_by_origin(platform="discord", chat_id=thread_id, thread_id=thread_id)
        return bool(session_id) and any(marker in str(row.get("content")) for row in db.get_messages_as_conversation(
            session_id, include_ancestors=True, include_compacted=True))
    finally:
        release_or_close(db)


def _register_threads(home: Path) -> None:
    """Make replies reach the agent in every task thread that still needs it.
    Whatever fails or is cut short here stays owed and is retried next tick."""
    from .core import file_lock

    try:
        # A create and the tick must not both open the same session.
        with file_lock(home / "home_server" / ".threads.lock"):
            for item in _call_bridge({"op": "unregistered", "home": str(home)})["threads"]:
                if _seed_thread(item["thread_id"], item["thread_name"], item["opening_text"], item["marker"]):
                    _call_bridge({"op": "registered", "home": str(home),
                                  "task_id": item["task_id"], "thread_id": item["thread_id"]})
    except Exception as exc:
        logger.warning("Task thread registration pending for %s: %s", home, exc)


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
                failures.append((item["task_id"], _redact(exc)))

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
    _call_bridge(dict(env, op="activated", task_id=item["task_id"], link_job_id=job["id"],
                      checked_at=datetime.now(timezone.utc).isoformat()))


def _sync_job_text(home: Path, env: Dict[str, Any], job_ids: List[str]) -> Tuple[Dict[str, str], List[str]]:
    """Give jobs this feature created the text their tasks have now. Returns
    the jobs that failed, which the next tick retries, and those left alone
    because their prompt may have been edited by hand."""
    from cron.jobs import _jobs_lock, load_jobs, update_job, use_cron_store
    from cron.lifecycle_guard import check_gateway_lifecycle

    if not job_ids:
        return {}, []
    failed: Dict[str, str] = {}
    try:
        with use_cron_store(home), _jobs_lock():
            prompts = {job["id"]: str(job.get("prompt") or "") for job in load_jobs() if job["id"] in job_ids}
            plan = _call_bridge(dict(env, op="job_prompts", prompts=prompts))
            for item in plan["work"] or []:
                try:
                    check_gateway_lifecycle(item["prompt"])  # update_job does not
                    update_job(item["job_id"], {"prompt": item["prompt"]})
                except Exception as exc:
                    failed[item["job_id"]] = f"Task {item['task_id']}: cron job text: {_redact(exc)}"
            return failed, plan["edited"] or []
    except Exception as exc:
        return dict.fromkeys(job_ids, f"Cron job text: {_redact(exc)}"), []


def _validate_watcher(home: Path, wake: Dict[str, Any]) -> None:
    if wake["kind"] not in ("existing_job", "job"):
        return
    from cron.jobs import (
        _next_run_or_reject_past_oneshot,
        get_job,
        load_jobs,
        parse_schedule,
        use_cron_store,
    )

    with use_cron_store(home):
        if wake["kind"] == "existing_job":
            if get_job(wake["job_id"]) is None:
                raise RuntimeError(f"track_task: no cron job {wake['job_id']!r} to attach")
            return
        schedule = wake["schedule"]
        try:
            parsed = parse_schedule(schedule)
            if parsed.get("minutes") == 0:
                raise ValueError("interval must be positive")
            if not _next_run_or_reject_past_oneshot(parsed, "task watcher", schedule, ""):
                raise ValueError("no next run")
        except (ValueError, OverflowError) as exc:
            raise ValueError(f"Invalid watcher schedule: {exc}") from exc
        load_jobs()  # an unreadable store must refuse before anything is saved


def _created_from(session_id: str) -> Dict[str, Any]:
    """The profile and conversation a new task belongs to, as the runtime knows them. The
    model has no say in it: a reply in the task's thread reaches the conversation named here."""
    from agent.delegation_context import is_delegated_child_context
    from gateway.session_context import get_session_env
    from hermes_cli.profiles import get_active_profile_name
    from utils import is_truthy_value

    profile = get_active_profile_name()
    if is_truthy_value(get_session_env("HERMES_CRON_SESSION")):
        return {"profile": profile}  # nobody replies to a scheduled run
    return {"profile": profile, "origin": {
        "profile": get_session_env("HERMES_SESSION_PROFILE") or profile,
        "platform": get_session_env("HERMES_SESSION_PLATFORM"),
        "session_key": get_session_env("HERMES_SESSION_KEY"),
        "session_id": session_id,
        "chat_id": get_session_env("HERMES_SESSION_CHAT_ID"),
        "thread_id": get_session_env("HERMES_SESSION_THREAD_ID"),
        "user_id": get_session_env("HERMES_SESSION_USER_ID"),
        "delegated": is_delegated_child_context(),
    }}


def _create(call: Dict[str, Any], home: Path, env: Dict[str, Any]) -> Dict[str, Any]:
    wake, task_id = call["create"]["wake"], call["create"]["id"]
    _validate_watcher(home, wake)
    result = _call_saving(_with_owner(env), call, lambda t: t["id"] == task_id)
    task = result.get("task") or {}
    thread_id = str(task.get("thread_id") or "")

    if result.get("pending"):
        return {"ok": True, "task_id": task_id, "state": task.get("state"),
                "note": "Task saved, thread confirmation pending. Do not recreate. "
                        + _redact(result["pending"])}

    if wake["kind"] == "job":
        try:
            _setup_watchers(home, env, task_id)
        except Exception as exc:
            reason = f"cron job creation failed: {_redact(exc)}"
            raise RuntimeError(f"{reason}. {_compensate_drop(env, task_id, reason)}") from exc

    _register_threads(home)
    return {
        "ok": True,
        "task_id": task.get("id"),
        "state": task.get("state"),
        "thread_id": thread_id,
        "thread_url": result.get("thread_url"),
        "note": "Task created. Reply to the user with the thread link.",
    }


def _compensate_drop(env: Dict[str, Any], task_id: str, reason: str) -> str:
    """Undo a create whose watcher failed, and say what became of the task."""
    try:
        done = "note" not in _finish_or_drop({"op": "drop", "ref": task_id, "reason": reason}, Path(env["home"]), env)
    except Exception:
        logger.warning("compensation pending for task %s", task_id, exc_info=True)
        done = False
    if not done:
        return f"Task {task_id} saved; cleanup pending. Check before retrying."
    return f"Task {task_id} was dropped again and its thread closed."


def _remove_watchers(home: Path, task_id: str = "") -> List[str]:
    """Remove the cron jobs closed tasks leave behind. Returns their IDs."""
    from cron.jobs import _jobs_lock, get_job, load_jobs, remove_job, use_cron_store

    request = {"op": "removals", "home": str(home), "task_id": task_id}
    if not _call_bridge(request).get("pending"):
        return []
    removed = []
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
            removed.append(job_id)
    return list(filter(None, removed))


def _call_saving(env: Dict[str, Any], call: Dict[str, Any], accepted: Callable[[Dict[str, Any]], bool]) -> Dict[str, Any]:
    """Send a call that saves before it delivers.

    The bridge can die after saving but before it answers. The record then
    tells whether the call was accepted.
    """
    try:
        return _call_bridge({**env, **call})
    except Exception as exc:
        try:
            records = _call_bridge(dict(env, op="list", include_closed=True)).get("tasks") or []
        except Exception:
            logger.warning("could not check what was saved", exc_info=True)
            raise exc
        saved = next(filter(accepted, records), None)
        if saved is None:
            raise
        logger.warning("task %s was saved, but the answer was lost: %s", saved["id"], exc)
        return {"task": saved, "pending": str(exc)}


def _finish_or_drop(call: Dict[str, Any], home: Path, env: Dict[str, Any]) -> Dict[str, Any]:
    state, text = "dropped", call.get("reason")
    if call["op"] == "finish":
        env = _with_owner(env)
        state, text = "done", call.get("result")
    response = _call_saving(env, call, lambda t: t["id"] == call["ref"]
                            and state in (t["state"], t.get("pending_close")) and t.get("close_reason") == text)
    task = response["task"]
    result = {
        "ok": True,
        "task_id": task["id"],
        "state": task["state"],
        "already_done": bool(response.get("already_done")),
        "thread_url": response.get("thread_url"),
        "removed_job_id": None,
    }
    if task.get("pending_close"):
        result["note"] = ("Outcome saved; the task closes at the next check. Do not repeat this call. "
                          + _redact(response["pending"]))
    elif task["wake"]["kind"] == "job" or response.get("remove_job_id"):
        # Only a job this feature created is removed, with the last task that links it.
        try:
            result["removed_job_id"] = next(iter(_remove_watchers(home, task["id"])), None)
        except Exception as exc:
            result["note"] = ("Task closed; its cron job is removed at the next check. Do not repeat this call. "
                              + _redact(exc))
    if response.get("retarget"):
        from cron.jobs import use_cron_store

        try:
            with use_cron_store(home):
                _retarget_watcher(response["retarget"])
        except Exception as exc:
            logger.warning("the next check moves the deliveries of %s: %s", response["retarget"]["job_id"], exc)
    return result


def route_reply(*, platform: str = "", parent_chat_id: str = "", thread_id: str = "", user_id: str = "",
                **_kwargs: Any) -> Optional[Dict[str, str]]:
    """``resolve_session_route`` hook: the owner's message in a task's thread belongs to the
    conversation the task was created in, and says what the task was waiting for."""
    meta = tasks_channel_meta() if platform == "discord" else None
    if meta is None or str(meta["id"]) != parent_chat_id:
        return None
    from hermes_cli.profiles import get_active_profile_name

    found = _call_bridge({"op": "thread_task", "home": str(get_hermes_home()), "thread_id": thread_id,
                          "user_id": user_id, "profile": get_active_profile_name()})["found"]
    if not found:
        return None
    task, request, origin = found["task"], found.get("request"), found.get("origin") or {}
    note = (f"The owner wrote this message in the Discord thread of tracked task {task['id']} "
            f"({task['title']}), and your answer is posted there. The task is {task['state']}: {task['what']}")
    if request:
        link = f" ({request['link']})" if request.get("link") else ""
        note += (f"\nWhen the message was sent, the task was waiting for the owner: {request['what']}{link}\n"
                 f"Expected reply: {request['reply']}\nIf the message settles that, call `track_task` with "
                 f"action=\"update\", task_id=\"{task['id']}\" and updates={{\"needs_you\": \"\"}}, "
                 "or finish the task if it is done.")
    return {"note": note, "user_id": user_id,
            "session_key": origin.get("session_key", ""), "session_id": origin.get("session_id", "")}


def handle_track_task(args: Dict[str, Any], **kwargs: Any) -> str:
    """Registry handler for the track_task tool. Returns a JSON string."""
    home = get_hermes_home()
    try:
        env = _bridge_env(home)
        plan = _call_bridge(dict(env, op="read_args", args=args))
        call = plan["call"]
        if plan["job_prompt"]:
            from cron.lifecycle_guard import check_gateway_lifecycle

            # The cron store checks the same text at best after the task is saved.
            check_gateway_lifecycle(plan["job_prompt"])
        if call["op"] == "create":
            result = _create(call, home, {**env, **_created_from(str(kwargs.get("session_id") or ""))})
        elif call["op"] in ("finish", "drop"):
            result = _finish_or_drop(call, home, env)
        else:
            if (call.get("update") or {}).get("needs_you"):
                env = _with_owner(env)
            result = _call_bridge({**env, **call})
            notes = []
            if pending := result.pop("pending", None):
                notes.append("Question saved; it is posted at the next check. Do not repeat this call. "
                             + _redact(pending))
            if plan["job_prompt"] and result["task"]["wake"].get("job_owned"):
                job_id = result["task"]["wake"]["job_id"]
                failed, edited = _sync_job_text(home, env, [job_id])
                if failed:
                    notes.append(f"Task updated. Its cron job gets the new text at the next check. {failed[job_id]}")
                elif edited:
                    notes.append(f"Task updated, but its cron job {job_id} keeps its prompt, which may have been "
                                 "edited by hand. Edit the job itself if it should change too.")
            if notes:
                result["note"] = " ".join(notes)
    except Exception as exc:
        return json.dumps({"ok": False, "error": _redact(exc)})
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
    the gate: a user-deleted tasks channel is never recreated here. A recorded
    forum only gains the state tags it was set up without.
    """
    from plugins.home_server.core import state_path

    token = set_hermes_home_override(str(home))
    try:
        return state_path().is_file() and _provision_tasks_channel(home)
    finally:
        reset_hermes_home_override(token)


def _add_new_forum_tags(state: Dict[str, Any], recorded: Dict[str, Any]) -> bool:
    from plugins.home_server.core import (
        CHANNEL_TYPE_FORUM,
        TASKS_FORUM_TAGS,
        HomeServerError,
        discord_client,
        save_state,
    )

    known = recorded.get("tags") or {}
    if recorded.get("kind") != CHANNEL_TYPE_FORUM or set(TASKS_FORUM_TAGS) <= set(known):
        return False
    try:
        offered = discord_client().ensure_forum_tags(str(recorded["id"]), TASKS_FORUM_TAGS)
    except HomeServerError as exc:
        if exc.status != 404:
            raise
        return False  # the user deleted it
    recorded["tags"] = {name: offered[name] for name in TASKS_FORUM_TAGS if name in offered}
    save_state(state)
    return True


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
        guild_id = str(state.get("guild_id") or "")
        if guild_id != config["guild_id"]:
            return False
        meta = state.setdefault("channel_meta", {})
        if meta.get("tasks"):
            return _add_new_forum_tags(state, meta["tasks"])
        category_id = str((state.get("categories") or {}).get("chat") or "")
        if not category_id:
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


def _retarget_watcher(target: Dict[str, str], move_link: bool = True) -> None:
    from cron.jobs import _jobs_lock, get_job, update_job

    with _jobs_lock():  # or an edit made in between would be undone
        job = get_job(target["job_id"])
        if not job or job.get("deliver") != target["previous"]:
            return  # removed or already changed since the tick's snapshot
        # Update only the generated link at the end, never watcher instructions.
        prefix, separator, tail = job["prompt"].rpartition("- The task's Discord thread is ")
        updates = {"deliver": target["delivery"]}
        if move_link and separator and tail.startswith("https://discord.com/channels/"):
            updates["prompt"] = prefix + separator + target["url"] + tail[len(tail.split()[0]):]
        update_job(job["id"], updates)


def _tick_home(home: Path) -> None:
    """One tick for one home: gather cron facts, run the Go tick, register
    any threads still waiting for it."""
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
        job_ids = {
            str((task.get("wake") or {}).get("job_id"))
            for task in listed.get("tasks") or []
            if (task.get("wake") or {}).get("kind") in ("job", "existing_job")
            and (task.get("wake") or {}).get("job_id")
        }
        facts: Dict[str, Any] = {}
        if job_ids:
            from cron.jobs import use_cron_store

            with use_cron_store(home):
                facts = _gather_job_facts(sorted(job_ids))
        result = _call_bridge(dict(env, op="tick", jobs=facts))
        errors = []
        if any((task.get("wake") or {}).get("setup_key") for task in listed["tasks"]):
            errors += _setup_watchers(home, env)
        failed, _ = _sync_job_text(home, env, [
            task["wake"]["job_id"] for task in listed["tasks"]
            if task["wake"].get("job_owned") and facts.get(task["wake"]["job_id"], {}).get("exists")])
        errors += sorted(set(failed.values()))
        if errors:
            result["errors"] = (result.get("errors") or []) + errors
        if result.get("retarget"):
            from cron.jobs import use_cron_store

            with use_cron_store(home):
                for target in result["retarget"]:
                    # An old text with a new link would look edited by hand.
                    _retarget_watcher(target, move_link=target["job_id"] not in failed)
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
        # Even a tick that failed or timed out may have made threads.
        try:
            _register_threads(home)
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

Track your own long work too, without being asked. When work you are doing will continue after your reply, for example in a background delegation or process, call `track_task` with action="create", task_type="working" and wake={"kind": "check_by", "at": "when you expect to finish"}, and link the thread in that reply. If an open task already covers the work, keep using it instead of creating a second one; action="list" shows the open tasks. Keep a working task current with updates={"progress": "one short line"}, which edits its opening post without a ping. As soon as you know that the finish time moves, set the new one with updates={"check_by": "new time"}. When the work ends, finish the task with the result, also if it failed. Work you complete within the turn gets no task.

If a task needs input, call `track_task` with action="update", task_id and updates={"needs_you": "your specific question"}. This pings the owner once in the thread without stopping the wake. Reuse the same wording for the same need. When answered, clear it with updates={"needs_you": ""}. Do the same when the owner has answered a repeating reminder that should go on."""

_TOOL_SCHEMA: Dict[str, Any] = {
    "name": "track_task",
    "description": (
        "Track something the user asked to be reminded about, kept an eye on, "
        "or told about when done. Also track your own work, without being asked, "
        "whenever it will continue after your reply (for example a background "
        "delegation or process): create a working task, or reuse the open task for "
        "that work, link its thread, and finish it when the work ends. Work completed "
        "within the turn gets no task. Creates a durable task with its own Discord "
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
                "enum": ["reminder", "waiting", "working"],
                "description": "reminder = you owe the user a ping; waiting = waiting on someone/something; working = you are doing the work yourself, needs a check_by wake (create)",
            },
            "what": {"type": "string", "description": "what is being tracked (create)"},
            "hear_back": {"type": "string", "description": "when the user will hear back (create)"},
            "stop_condition": {"type": "string", "description": "when tracking ends (create)"},
            "source_link": {"type": "string", "description": "optional link back to the source (create)"},
            "progress": {"type": "string", "description": "where the work stands, one short line (create, working only)"},
            "wake": {
                "type": "object",
                "description": "what wakes this task — required on create",
                "properties": {
                    "kind": {
                        "type": "string",
                        "enum": ["due", "job", "existing_job", "check_by"],
                        "description": "due = remind at a time; job = new cron job watches; existing_job = watch a job the user already has; check_by = needs the user after a deadline, or for a working task the time you expect to finish",
                    },
                    "at": {"type": "string", "description": "RFC3339 timestamp or duration like 30m/2h/1d (due, check_by)"},
                    "repeat_seconds": {"type": "integer", "description": "repeat interval in seconds, at least 60 (due, optional)"},
                    "prompt": {"type": "string", "description": "what the new cron job checks (job)"},
                    "schedule": {"type": "string", "description": "cron schedule: 30m, every 2h, 0 9 * * *, ... (job)"},
                    "job_id": {"type": "string", "description": "id of the user's existing cron job (existing_job)"},
                },
                "required": ["kind"],
                "additionalProperties": False,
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
                    "repeat_every_seconds": {"type": "integer", "description": "at least 60; 0 stops repeating"},
                    "check_by": {"type": "string", "description": "new deadline, or new expected finish time of a working task"},
                    "progress": {
                        "type": "string",
                        "description": "Where your work stands, one short line (working tasks only). Edits the opening post without a ping; empty string clears it.",
                    },
                    "needs_you": {
                        "type": "string",
                        "description": "Question to ping the owner once in the task thread. Reuse wording until the need changes; empty string clears it after an answer. Omit to leave unchanged.",
                    },
                    "needs_you_link": {
                        "type": "string",
                        "description": "With needs_you: full http(s) link to where the owner has to act, unless that is the thread.",
                    },
                    "needs_you_reply": {
                        "type": "string",
                        "description": "With needs_you: what the owner should reply in the thread, in a few words, e.g. \"approved\", or what to change.",
                    },
                },
                "additionalProperties": False,
            },
            "result": {"type": "string", "description": "the outcome to post (finish)"},
            "reason": {"type": "string", "description": "why the task is dropped (drop)"},
            "include_closed": {"type": "boolean", "description": "include done/dropped tasks (list)"},
        },
        "required": ["action"],
        "additionalProperties": False,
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
    ctx.register_hook("resolve_session_route", route_reply)
    ctx.register_system_prompt_section("home_server_tasks", _tasks_prompt_section)
