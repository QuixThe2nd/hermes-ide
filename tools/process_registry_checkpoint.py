"""Running-process checkpoint persistence and PID-safe recovery.

Every process with a registry shares one ``processes.json`` per home, and during an overlap
restart that includes several live gateways. Each entry therefore names the process tracking it
(``_OWNER_FIELDS``), and every writer merges under a file lock instead of overwriting the file.
"""

import json
import logging
import os
import time
from contextlib import contextmanager
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple

from agent.redact import redact_sensitive_text

logger = logging.getLogger("tools.process_registry")

_OWNER_FIELDS = ("owner_pid", "owner_start_time", "owner_is_gateway")


@contextmanager
def _locked_checkpoint() -> Iterator[Tuple[Any, List[Dict[str, Any]]]]:
    """``(path, entries)`` of the active profile's checkpoint, locked against other processes.
    Take ``registry._lock`` only inside this lock, never around it."""
    from tools.process_registry import _checkpoint_path
    from tools.skill_usage import skill_file_lock

    path = _checkpoint_path()
    with skill_file_lock(path.with_suffix(".json.lock")):
        # Any other read error must stop the caller: merging into nothing would erase the file.
        try:
            entries = json.loads(path.read_text(encoding="utf-8-sig"))
        except (FileNotFoundError, ValueError):
            entries = []
        yield path, [e for e in entries if isinstance(e, dict)] if isinstance(entries, list) else []


class ProcessCheckpointMixin:
    # ----- Checkpoint (crash recovery) -----

    # Only gateways recover the checkpoint, and only a gateway's entries may pass to another one.
    _is_gateway = False

    def _own_stamp(self) -> Dict[str, Any]:
        pid = os.getpid()
        return dict(zip(_OWNER_FIELDS, (pid, self._safe_host_start_time(pid), self._is_gateway)))

    def _live_owner(self, entry: Dict[str, Any]) -> Optional[Tuple[int, Optional[int]]]:
        """``(pid, start time)`` of the live process tracking *entry*, or None when nobody is."""
        owner = pid, start_time = entry.get("owner_pid"), entry.get("owner_start_time")
        if not pid:
            return None
        # This process is alive by definition; only another owner needs the pid-reuse probe.
        if owner == (os.getpid(), self._safe_host_start_time(os.getpid())):
            return owner
        return owner if self._host_pid_is_ours(pid, start_time) else None

    def _is_recoverable(self, entry: Dict[str, Any]) -> bool:
        """Whether a gateway reading *entry* now would adopt its process or still has a unit to reap."""
        return entry.get("pid_scope", "host") == "host" and bool(
            entry.get("systemd_unit") or self._host_pid_is_ours(entry.get("pid"), entry.get("host_start_time")))

    def _checkpoint_entry(self, session: Any, stamp: Dict[str, Any]) -> Dict[str, Any]:
        from tools.process_registry import _CHECKPOINT_FIELDS

        # Backfill the start time so recovery can detect PID recycling
        # even for sessions spawned before this field existed.
        if session.host_start_time is None and session.pid_scope == "host" and session.pid:
            session.host_start_time = self._safe_host_start_time(session.pid)
        entry = {"session_id": session.id, **{f: getattr(session, f) for f in _CHECKPOINT_FIELDS}, **stamp}
        # Redact inline credentials before persisting (~/.hermes/processes.json).
        # Recovery uses command only for display (adoption re-validates the
        # PID, never re-runs it), so masking is lossless.
        # See #77484.
        entry["command"] = redact_sensitive_text(session.command, code_file=True)
        entry["description"] = redact_sensitive_text(session.description)
        entry["owner_task_id"] = session.owner_task_id or session.task_id
        return entry

    def _write_checkpoint(self):
        """Merge this process's running sessions into the checkpoint file atomically."""
        from utils import atomic_json_write

        try:
            with _locked_checkpoint() as (path, listed):
                with self._lock:
                    tracked = {s.id: s for s in self._running.values() if not s.exited}
                    unresolved = set(self._unresolved_entries)
                stamp, entries, added = self._own_stamp(), [], []
                for entry in listed:
                    session_id = entry.get("session_id")
                    owner, session = self._live_owner(entry), tracked.pop(session_id, None)
                    if owner and owner[0] != stamp["owner_pid"]:
                        entries.append(entry)
                    elif session:
                        entries.append(self._checkpoint_entry(session, stamp))
                    # An unresolved entry is only ever kept, never added: its absence means that it
                    # belongs to another profile, or that a successor settled it.
                    elif session_id in unresolved or (not owner and self._is_recoverable(entry)):
                        entries.append(entry)
                for session in tracked.values():
                    # Another gateway retired this process; listing it again would undo that.
                    if session._checkpointed and session.pid_scope == "host" and (
                            not self._host_pid_is_ours(session.pid, session.host_start_time)):
                        continue
                    entries.append(self._checkpoint_entry(session, stamp))
                    added.append(session)
                atomic_json_write(path, entries)
                for session in added:
                    session._checkpointed = True
        except Exception as e:
            logger.debug("Failed to write checkpoint file: %s", e, exc_info=True)

    def _claim_checkpoint(self) -> List[Dict[str, Any]]:
        """Take over the entries a starting gateway is about to recover, and return them.

        Recovery can wait on systemd for every entry. Claiming first shows a gateway that closes in
        the meantime that these processes have a successor. A live CLI session's entries stay its own.
        Until recovery has settled an entry it counts as unresolved, so that no write drops it.
        """
        from utils import atomic_json_write

        claimed, entries = [], []
        with _locked_checkpoint() as (path, listed):
            stamp = self._own_stamp()
            for entry in listed:
                if entry.get("owner_is_gateway") or not self._live_owner(entry):
                    claimed.append({k: v for k, v in entry.items() if k not in _OWNER_FIELDS})
                    if entry.get("pid_scope", "host") == "host" and (entry.get("pid") or entry.get("systemd_unit")):
                        entry = {**entry, **stamp}
                        with self._lock:
                            self._unresolved_entries.add(entry.get("session_id"))
                entries.append(entry)
            if claimed:
                try:
                    atomic_json_write(path, entries)
                except Exception as e:
                    logger.warning(
                        "Could not claim the process checkpoint; a closing gateway may kill its processes: %s", e)
        return claimed

    def release_to_successor(self, starting: Iterable[Tuple[int, int]] = ()) -> int:
        """Stop tracking every process that now belongs to a live successor gateway, so nothing this
        gateway still does while closing can kill it. Returns how many were released.

        A process belongs to a successor that claimed its checkpoint entry. *starting* names live
        successors, as ``(pid, start time)``, that are still booting: until one of them has claimed
        something here it has yet to read the file, and will adopt whatever is recoverable in it.
        The run of a delegation the next gateway takes over is left alone even if none is there yet.
        """
        from tools.async_delegation_handover import units_left_running
        from utils import atomic_json_write

        delegated = units_left_running()
        released, entries = [], []
        with _locked_checkpoint() as (path, listed):
            owners = [self._live_owner(entry) for entry in listed]
            will_read = any(successor not in owners for successor in starting)
            with self._lock:
                tracked = set(self._running)
            for entry, owner in zip(listed, owners):
                if entry.get("session_id") in tracked:
                    if owner and owner[0] != os.getpid():
                        released.append(entry["session_id"])
                    elif (will_read or entry.get("systemd_unit") in delegated) and self._is_recoverable(entry):
                        released.append(entry["session_id"])
                        # Left with this gateway's stamp, its next write would drop the entry.
                        entry = {k: v for k, v in entry.items() if k not in _OWNER_FIELDS}
                entries.append(entry)
            if released:
                atomic_json_write(path, entries)
                with self._lock:
                    for session_id in released:
                        self._running.pop(session_id, None)
        return len(released)

    def recover_from_checkpoint(self) -> int:
        """On gateway startup, probe PIDs from the checkpoint file; returns how many
        were recovered as detached sessions."""
        from tools.process_registry import (
            ProcessSession, _CHECKPOINT_FIELDS, _checkpoint_path,
            _CHECKPOINT_DEFAULTS, _WATCHER_ROUTE_KEYS, _stop_systemd_unit,
        )
        from tools.harness_persist import recorded_result

        self._is_gateway = True
        if not _checkpoint_path().exists():
            return 0
        entries = self._claim_checkpoint()
        if not entries:
            return 0
        recovered, unresolved = 0, set()
        for entry in entries:
            pid, pid_scope = entry.get("pid"), entry.get("pid_scope", "host")
            systemd_unit = entry.get("systemd_unit", "") or ""
            if not pid and not systemd_unit:
                continue
            # The registry is process-global, so every profile's checkpoint carries every live
            # process; a multiplexer recovering several homes must adopt each session once.
            with self._lock:
                already_tracked = entry.get("session_id") in self._running
            if already_tracked:
                continue
            if pid_scope != "host":  # in-sandbox PIDs mean nothing once the env handle is gone
                logger.info(
                    "Skipping recovery for non-host process: %s (pid=%s, scope=%s)",
                    entry.get("command", "unknown")[:60], pid, pid_scope)
                continue
            # Alive AND the same process: across a restart the kernel may have
            # recycled the PID onto a stranger, and adopting it would let a later
            # kill tree-kill e.g. a browser.
            if not self._host_pid_is_ours(pid, entry.get("host_start_time")):
                live_pid = None
                if systemd_unit:
                    from tools.harness_persist import UnitStateUnknown, active_service_main_pid
                    try:
                        live_pid = active_service_main_pid(systemd_unit)
                    except UnitStateUnknown as exc:
                        logger.warning(
                            "Not recovering session %s yet: %s; leaving the unit alone and "
                            "retaining its checkpoint entry for the next startup",
                            entry.get("session_id", "?"), exc)
                        unresolved.add(entry.get("session_id"))
                        continue
                if live_pid and self._host_pid_is_ours(live_pid, self._safe_host_start_time(live_pid)):
                    entry = dict(entry)
                    entry["pid"] = live_pid
                    entry["host_start_time"] = self._safe_host_start_time(live_pid)
                    pid = live_pid
                else:
                    if self._is_host_pid_alive(pid):
                        logger.info(
                            "Not recovering session %s: pid %d is alive but its "
                            "start time no longer matches — PID was recycled onto "
                            "an unrelated process; refusing to adopt it.",
                            entry.get("session_id", "?"), pid)
                    if systemd_unit and not _stop_systemd_unit(systemd_unit):
                        logger.warning(
                            "Could not reap persisted scope %s for dead wrapper pid %s; "
                            "retaining checkpoint entry for the next startup",
                            systemd_unit, pid)
                        unresolved.add(entry.get("session_id"))
                        continue
                    if not entry.get("watcher_interval") or (
                            recorded_result(entry.get("output_path", ""), 0)[0] is None):
                        continue
                    # It ended between two gateways. Its watcher reports what it recorded.
            fields = {f: entry.get(f, _CHECKPOINT_DEFAULTS[f]) for f in _CHECKPOINT_FIELDS}
            fields.update(
                command=entry.get("command", "unknown"),
                owner_task_id=entry.get("owner_task_id", "") or entry.get("task_id", ""),
                started_at=entry.get("started_at", time.time()))
            # detached: can report status + kill, and what the run recorded once it ended
            session = ProcessSession(id=entry["session_id"], detached=True, _checkpointed=True, **fields)
            with self._lock:
                self._running[session.id] = session
            recovered += 1
            logger.info("Recovered detached process: %s (pid=%s)", session.command[:60], pid)
            # Re-enqueue watcher so gateway can resume notifications
            if session.watcher_interval > 0:
                self.pending_watchers.append({
                    "session_id": session.id,
                    "check_interval": session.watcher_interval,
                    "session_key": session.session_key,
                    **{key: getattr(session, f"watcher_{key}") for key in _WATCHER_ROUTE_KEYS},
                    "notify_on_complete": session.notify_on_complete,
                    "parent_session_id": session.parent_session_id,
                })
        # An id settled here needs no keeping in another profile's file either.
        with self._lock:
            self._unresolved_entries -= {entry.get("session_id") for entry in entries} - unresolved
        self._write_checkpoint()
        return recovered
