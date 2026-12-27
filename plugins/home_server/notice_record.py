"""Whether a profile was already told that its outbox takes plain messages.

Twin of ``internal/outboxnotice`` (Go), which states the contract;
``internal/outboxnotice/testdata/notice_cases.json`` is asserted against both.
The record has its own file because ``reconcile`` rebuilds ``state.json`` from a
fixed key set. Its existence is the record; the content is for a person reading it.
"""

from __future__ import annotations

import json
import os
from pathlib import Path


def record_path(home: str | Path) -> Path:
    return Path(home, "home_server", "outbox_notice.json")


def is_recorded(home: str | Path) -> bool:
    return os.path.lexists(record_path(home))


def record(home: str | Path, status: str) -> bool:
    """Durably store *status* for *home*; False when a record already exists. Raises ``OSError``."""
    path = record_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        return False
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"status": status}, handle)
            handle.flush()
            os.fsync(handle.fileno())
    except OSError:
        release(home)
        raise
    return True


def release(home: str | Path) -> None:
    record_path(home).unlink(missing_ok=True)


def refused(status: int) -> bool:
    """Whether a send that failed with this HTTP status (0: no response) certainly posted nothing."""
    return 400 <= status < 500 and status != 408


def applies(*, require_mention: bool, newly_exempt: bool, admitted: bool, threaded: bool, gated: bool) -> bool:
    """Whether the notice is both true and news for an outbox its adapter treats this way."""
    return require_mention and newly_exempt and admitted and threaded and not gated
