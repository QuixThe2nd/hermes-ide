"""Gives each profile this gateway serves one agent run that updates its memories after the
Hermes IDE → Mesmer rename.

``internal/renamememory`` (Go) decides whether a profile gets a run, backs it up and writes the
agent's instructions. This housekeeping chore gathers the facts inside the profile's own scope and
creates the one-shot cron job it asks for.
"""
from __future__ import annotations

import json
import logging
import subprocess
from pathlib import Path
from typing import Any, Callable, Dict

from gateway.gobuild import HelperBinary
from hermes_cli.rename_memory import is_settled, read_record

logger = logging.getLogger(__name__)

_HELPER = HelperBinary(
    module="renamememory",
    sources=("go.mod", "backup.go", "plan.go", "prompt.go", "state.go", "cmd/renamememory/main.go"),
    build_target="./cmd/renamememory", cache_dir="renamememory", binary_stem="renamememory",
    label="renamememory", failure_hint="memories keep the old product name until a later start",
)
_TOOLSETS = ("memory", "skills", "file", "file_readonly")


def memory_update_chore(runner) -> Callable[[], None]:
    """Build the chore. Profiles that are finished, opted out or broken are left alone until the
    next gateway start; one profile's error never holds up the others."""
    left_alone: set[Path] = set()
    warmed = False

    def _tick() -> None:
        nonlocal warmed
        if runner is None:
            return
        from gateway.run import _cron_tick_profile_homes, _profile_runtime_scope
        from cron.jobs import use_cron_store
        from hermes_cli.profiles import get_active_profile_name
        from hermes_constants import get_hermes_home

        shared = runner.config.multiplex_profiles
        homes = (_cron_tick_profile_homes(runner.config) if shared
                 else [(get_active_profile_name() or "default", get_hermes_home())])
        waiting = [(name, Path(home)) for name, home in homes
                   if Path(home) not in left_alone and not is_settled(Path(home))]
        if not waiting:
            return
        binary = _HELPER.peek()
        if binary is None:
            if not warmed:
                warmed = True
                _HELPER.warm()
            return
        for name, home in waiting:
            try:
                if shared:
                    with _profile_runtime_scope(home, hydrate_secrets=False), use_cron_store(home):
                        finished = _advance(binary, name, home)
                else:
                    finished = _advance(binary, name, home)
            except Exception as exc:
                finished = True
                logger.warning("Mesmer rename: memory update for profile '%s' skipped until the next "
                               "gateway start: %s", name, exc)
            if finished:
                left_alone.add(home)

    return _tick


def _advance(binary: str, profile: str, home: Path) -> bool:
    """Move the profile in scope one step; True when this gateway need not look at it again."""
    from cron.scheduler import create_job_with_scheduler_registration
    from hermes_cli.config import cfg_get, load_config, require_parseable_user_config
    from hermes_cli.tools_config import _get_platform_tools
    from utils import is_truthy_value

    require_parseable_user_config()  # an unreadable file may hold the opt-out
    config = load_config()
    if not is_truthy_value(cfg_get(config, "memory", "rename_update"), default=True):
        return True
    allowed = _get_platform_tools(config, "cron")
    request = {"home": str(home), "profile": profile, "deliver": _report_target(),
               "toolsets": [name for name in _TOOLSETS if name in allowed],
               "run": _run_facts(read_record(home))}
    verdict = _ask(binary, request)
    if verdict.get("notice"):
        logger.warning("Mesmer rename: memory update for profile '%s': %s", profile, verdict["notice"])
    if verdict.get("job"):
        job = create_job_with_scheduler_registration(**verdict["job"])
        logger.info("Mesmer rename: memory update for profile '%s' scheduled as job %s", profile, job["id"])
        # Record the id now, so deleting the job before it runs counts as a "no".
        _ask(binary, {**request, "run": _run_facts(read_record(home))})
    return verdict["settled"]


def _run_facts(record: Dict[str, Any]) -> Dict[str, Any]:
    """What cron knows about the job of the attempt in *record*."""
    from cron.executions import latest_execution
    from cron.jobs import get_cron_output_dir, is_terminal_job, list_jobs

    if record.get("status") != "scheduled":
        return {}
    name, job_id = record["job_name"], record.get("job_id", "")
    job = next((j for j in list_jobs(include_disabled=True)
                if (j["id"] == job_id if job_id else j.get("name") == name)), None)
    job_id = job["id"] if job else job_id
    execution = (latest_execution(job_id) if job_id else None) or {}
    if job:
        phase = "finished" if is_terminal_job(job) else "pending"
    else:  # cron leaves a note when it drops an overdue job; deleting a job deletes its folder
        phase = "expired" if job_id and (get_cron_output_dir() / job_id).is_dir() else "missing"
    return {"job_name": name, "job_id": job_id, "job": phase,
            "execution": execution.get("status") or "", "error": execution.get("error") or ""}


def _report_target() -> str:
    """The profile's ``/setnotify`` channel, or ``local`` when it has none a cron job can reach."""
    from gateway.config import load_gateway_config
    from gateway.delivery import DeliveryTarget
    from tools.send_message_targets import resolve_send_target

    for platform, settings in load_gateway_config().platforms.items():
        channel = settings.notification_channel if settings.enabled else None
        if channel is None:
            continue
        wanted = (channel.chat_id, channel.thread_id)
        target = DeliveryTarget(platform, *wanted).to_string()
        if resolve_send_target(platform.value, target.partition(":")[2],
                               pass_unresolved_references=True)[:2] == wanted:
            return target
    return "local"


def _ask(binary: str, request: Dict[str, Any]) -> Dict[str, Any]:
    done = subprocess.run([binary], input=json.dumps(request), capture_output=True, text=True, timeout=60)
    if done.returncode != 0:
        raise RuntimeError(done.stderr.strip() or f"helper exited {done.returncode}")
    return json.loads(done.stdout)
