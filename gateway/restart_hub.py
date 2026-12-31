"""Opt-in Discord/Matrix hub bounce across a gateway restart — successor-side only.

``restart_hub`` (the ``restart`` tool, ``/restart --hub``, the control-socket
verb) asks the NEXT gateway process to bounce ``hermes-discord-hub.service``
after it comes up. The dying process must never run systemctl itself — a
SIGTERM to the gateway would kill the child mid-command — so the hand-off is a
small pending marker in HERMES_HOME, written before ``request_restart()`` and
consumed one-shot by the successor before its platform adapters attach.

The bounce is deliberately best-effort: a missing systemctl, a missing unit,
or a hub that was not replaced is a warning in the restart report, never a
failed gateway restart. The report persists to
``{HERMES_HOME}/.restart_hub_result.json`` so the restart-result composer and
the comeback notice can read it even though they run in other functions; it is
honoured only while fresh (``_STALE_RESULT_MAX_AGE_S``) so a leftover file
from an old restart cycle never annotates an unrelated later one.
"""

from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path
from typing import Any, Callable, Optional

from gateway.hub_refresh import HUB_UNIT, Outcome, refresh_hub
from utils import atomic_json_write

logger = logging.getLogger("gateway.run")

PENDING_FILENAME = ".restart_hub_pending.json"
RESULT_FILENAME = ".restart_hub_result.json"
# discord/matrix hub_client.py both log "Attached generation %s to <Discord|Matrix> hub pid %s"
ATTACHED_MARKER = "Attached generation"

# Cap the post-attach marker scan: one restart cycle's log growth, not a whole log.
_LOG_SCAN_MAX_BYTES = 4 * 1024 * 1024
# A result older than this belongs to an earlier restart cycle and is ignored.
_STALE_RESULT_MAX_AGE_S = 300.0

# In-process hand-off: the bounce (pre-adapter) asks for one attach check once the adapters started.
_bounce: dict[str, Any] = {}


def hub_pending_path(home: Path) -> Path:
    return Path(home) / PENDING_FILENAME


def hub_result_path(home: Path) -> Path:
    return Path(home) / RESULT_FILENAME


def write_hub_pending(home: Path, *, requested_at: Optional[float] = None) -> None:
    """Persist the opt-in hand-off: the NEXT gateway process bounces the hub unit."""
    atomic_json_write(
        hub_pending_path(home),
        {"restart_hub": True, "requested_at": time.time() if requested_at is None else requested_at},
        indent=None,
    )


def _read_report(home: Path) -> Optional[dict]:
    try:
        report = json.loads(hub_result_path(home).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    return report if isinstance(report, dict) else None


def _write_report(home: Path, report: dict) -> None:
    try:
        atomic_json_write(hub_result_path(home), report, indent=None)
    except Exception as exc:
        logger.warning("restart-hub: could not persist %s: %s", hub_result_path(home), exc)


def _record(home: Path, outcome: Outcome, log_offset: int, now: Callable[[], float]) -> None:
    _write_report(home, {
        "success": not outcome.warning,
        "warning": outcome.warning or None,
        "old_pid": outcome.old_pid or None,
        "new_pid": outcome.new_pid or None,
        "attached_generation": False,
        "log_offset": log_offset if outcome.old_pid else 0,  # 0: replaced earlier, maybe attached since
        "at": now(),
    })
    _bounce.clear()
    _bounce.update(home=home, verify_pending=True)


def _log_size(log_path: Path) -> int:
    try:
        return log_path.stat().st_size
    except OSError:
        return 0


def consume_restart_hub_bounce(
    home: Path,
    *,
    run: Optional[Callable[..., Any]] = None,
    sleep: Optional[Callable[[float], None]] = None,
    now: Callable[[], float] = time.time,
) -> bool:
    """Replace a hub that runs old code or that the predecessor asked to bounce.

    ``gateway/hub_refresh.py`` has the rules; a second call is a no-op. Never
    raises and never fails the restart: a failure is a warning in the report.
    Returns False, without a report, when nothing was owed.
    """
    home = Path(home)
    requested_at = _take_request(home, now)
    log_offset = _log_size(home / "logs" / "gateway.log")
    outcome = refresh_hub(requested_at, run=run, sleep=sleep)
    if outcome is None:
        return False
    logger.log(logging.WARNING if outcome.warning else logging.INFO, "restart-hub: %s", outcome.warning or (
        f"replaced the Discord hub (pid {outcome.old_pid or 'unknown'} -> {outcome.new_pid or 'not started yet'})"))
    _record(home, outcome, log_offset, now)
    return True


def _take_request(home: Path, now: Callable[[], float]) -> float:
    """Consume the pending marker; when the bounce was asked for, or 0."""
    pending = hub_pending_path(home)
    try:
        raw = pending.read_bytes()
        pending.unlink()
    except FileNotFoundError:
        return 0.0  # nobody asked, or another claimant consumed it first
    except OSError as exc:
        logger.warning("restart-hub: could not consume %s: %s", pending, exc)
        return 0.0
    try:
        payload = json.loads(raw)
    except ValueError:
        payload = None
    if not isinstance(payload, dict) or payload.get("restart_hub") is not True:
        return 0.0  # consumed, but not an opt-in hub bounce marker
    requested_at = payload.get("requested_at")
    return float(requested_at) if isinstance(requested_at, (int, float)) and requested_at > 0 else now()


def _attach_logged(home: Path, report: dict) -> bool:
    pid = report.get("new_pid") or rf"(?!{report.get('old_pid')}\b)\d+"  # unknown: any hub but the old one
    try:
        with (home / "logs" / "gateway.log").open("rb") as handle:
            size = handle.seek(0, 2)
            offset = report.get("log_offset", 0 if report.get("new_pid") else size)  # older code stored none
            handle.seek(max(size - _LOG_SCAN_MAX_BYTES, offset if offset <= size else 0))  # shorter: rotated
            data = handle.read(_LOG_SCAN_MAX_BYTES)
    except OSError:
        return False
    return re.search(rf"{ATTACHED_MARKER} .* hub pid {pid}\b", data.decode("utf-8", errors="replace")) is not None


def complete_restart_hub_report(home: Optional[Path] = None, *, now: Callable[[], float] = time.time) -> None:
    """Post-adapter pass: verify the hub attach marker and finalize the report.

    Runs once per bounce (module state set by
    :func:`consume_restart_hub_bounce`), scans only the bytes written since,
    and stamps ``attached_generation`` onto the persisted report. Idempotent;
    never raises.
    """
    if not _bounce.get("verify_pending"):
        return
    _bounce["verify_pending"] = False
    bounce_home = Path(home) if home is not None else _bounce.get("home")
    if bounce_home is None:
        return
    report = _read_report(bounce_home)
    if report is None:
        return
    report["attached_generation"] = marker_seen = _attach_logged(bounce_home, report)
    report["at"] = now()
    _write_report(bounce_home, report)
    logger.info(
        "restart-hub: hub attach marker %s in gateway.log after the bounce",
        "seen" if marker_seen else "not seen",
    )


def hub_report_line(report: Any) -> Optional[str]:
    """The one-line user-facing summary of a hub bounce report."""
    if not isinstance(report, dict) or not isinstance(report.get("success"), bool):
        return None
    old_pid, new_pid = report.get("old_pid"), report.get("new_pid")
    if old_pid and new_pid:
        pid_part = f"pid {old_pid} -> {new_pid}"
    elif new_pid:
        pid_part = f"pid {new_pid}"
    else:
        pid_part = "pid unknown"
    if report.get("success"):
        if old_pid and not new_pid:  # a detached hub: adapters start the next one when they connect
            return f"stopped the old Discord hub (pid {old_pid}); " + (
                "Attached generation seen" if report.get("attached_generation")
                else "its new pid is unknown until the first adapter starts it")
        if report.get("attached_generation"):
            return f"restarted {HUB_UNIT} ({pid_part}); Attached generation seen"
        return f"restarted {HUB_UNIT} ({pid_part}); adapters are reconnecting"
    reason = str(report.get("warning") or "hub bounce failed").strip() or "hub bounce failed"
    return f"warning — {reason}; gateway restart continued"


def load_hub_report_line(home: Path, *, now: Callable[[], float] = time.time) -> Optional[str]:
    """The report line for the hub bounce of THIS restart cycle, or None.

    None when no report exists, it is malformed, or it is older than
    ``_STALE_RESULT_MAX_AGE_S`` (a leftover from an earlier cycle must not
    annotate an unrelated restart).
    """
    report = _read_report(home)
    if report is None:
        return None
    try:
        age = now() - float(report.get("at") or 0)
    except (TypeError, ValueError):
        return None
    if age < 0 or age > _STALE_RESULT_MAX_AGE_S:
        return None
    report["attached_generation"] = report.get("attached_generation") or _attach_logged(home, report)
    return hub_report_line(report)
